"""The ephemeral restore target.

Safety notes, because this is the module that could hurt someone:

* firedrill only ever talks to a container it created itself. There is no
  code path here that connects to a DSN, so there is no code path that can be
  pointed at production by accident: the safest implementation of "refuses
  any target it did not create" is to have no other target.
* No port is published. Everything goes through `docker exec`, so the instance
  is not reachable from the host at all and there is no listening surface to
  bind a password to.
* The generated password is passed by *name* (`-e POSTGRES_PASSWORD`), letting
  Docker inherit the value from our environment. Passing `-e VAR=value` would
  put it in argv, and /proc/*/cmdline is world-readable. It is never written
  to disk and it is registered with finding.redact() so it cannot reach a
  report even by accident.
* The dump is bind-mounted read-only. "Never writes to the source" is then a
  property of the mount rather than a promise about our own code.
* Every container is sandboxed: all capabilities dropped but the few the
  images' own entrypoints need, no-new-privileges, and -- for a restore from
  files -- no network. A backup is untrusted input that can run code while it
  restores, and that code should find nothing to reach.
"""

from __future__ import annotations

import os
import pathlib
import secrets
import shutil
import subprocess
import time
import uuid

from . import finding

LABEL = "firedrill"
CONTAINER_PREFIX = "firedrill-"

# Where the archive appears inside the container. Fixed, so nothing has to
# interpolate a host path into a command.
DUMP_PATH = "/firedrill/dump"

DEFAULT_READY_TIMEOUT = 120

# The capabilities the images' root entrypoints use to prepare the data
# directory and step down to the database user with gosu, which are also what
# lets root inside read a mounted backup whatever its owner. Nothing else, and
# no-new-privileges so nothing in the container can gain more.
UNPRIVILEGED = [
    "--cap-drop", "ALL",
    "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
    "--cap-add", "SETGID", "--cap-add", "SETUID",
    "--security-opt", "no-new-privileges",
]

# A restore from files needs no network. Code a tampered backup runs during
# the restore -- psql's \!, COPY ... FROM PROGRAM, a restore_command in the
# backup's own config -- then has nowhere to send anything.
SANDBOX = ["--network", "none", *UNPRIVILEGED]


class DockerUnavailable(Exception):
    """Docker cannot be used. This is reported, never silently skipped."""


class TargetError(Exception):
    """The container could not be brought up or used."""


TIMED_OUT = 124  # same code coreutils `timeout` uses


class TimedOut(subprocess.CompletedProcess):
    """A command stopped at its timeout. Its returncode is TIMED_OUT; the type
    is what tells it apart from a command that exited 124 by itself."""


def _run(args: list[str], env: dict | None = None, timeout: float | None = 300):
    """A docker command that hangs past `timeout` comes back as a failed
    command (exit 124), not an exception. Every caller already handles a
    non-zero exit as "this did not work"; an exception instead escaped the
    whole run as a traceback, with no report at all. Seen live: one
    `pg_isready` probe stalled for 30s on a loaded Docker Desktop host and
    crashed a restore that had minutes of ready_timeout left.

    Output is decoded as UTF-8, never the platform default: on Windows that is
    cp1252, and one non-ASCII byte in a restore's output killed the reader and
    returned no output at all."""
    try:
        return subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, check=False
        )
    except subprocess.TimeoutExpired:
        return TimedOut(
            args, TIMED_OUT, stdout="", stderr=f"`{' '.join(args[:3])}` timed out after {timeout}s"
        )


def docker_available() -> tuple[bool, str]:
    """(usable, why-not). The 'why-not' is the whole point of this function.

    A missing daemon must produce a stated reason in the report. 'Could not be
    verified' is a legitimate outcome; a green tick because the restore never
    ran is not.
    """
    if shutil.which("docker") is None:
        return False, "the `docker` command is not on PATH"
    try:
        result = _run(["docker", "info", "--format", "{{.ServerVersion}}|{{.OSType}}"],
                      timeout=30)
    except OSError as exc:  # a timeout is already a failed result from _run
        return False, f"`docker info` did not complete: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return False, detail[-1] if detail else "`docker info` failed"

    server_version, _, os_type = result.stdout.strip().partition("|")

    # Measured on the ubuntu-24.04 runner: with an unreachable daemon,
    # `docker info --format ...` exits 0 and prints an empty server version.
    # Trusting the exit code therefore reported a dead daemon as usable, and
    # the drill fell through to the container-start path instead of saying it
    # could not verify anything. This tool exists to distrust exactly that kind
    # of exit code, so the probe checks the capability, not the status.
    if not server_version:
        return False, ("`docker info` returned no server version, so the daemon "
                       "is not reachable")

    # A Windows daemon in Windows-container mode answers `docker info` happily
    # and then cannot pull a linux-only postgres image. Unusable is the honest
    # answer, and it makes the container tests skip by name rather than die
    # halfway through with a pull error.
    if os_type and os_type != "linux":
        return False, (f"the docker daemon is in {os_type}-container mode; the "
                       "postgres images firedrill restores into are linux-only")

    return True, server_version


def image_for(major: str, flavour: str = "") -> str:
    """postgres:16 -- Debian, deliberately.

    The alpine variants are musl libc. Restoring a glibc-built production dump
    into musl guarantees a collation-environment mismatch, which is precisely
    the silent corruption the collation check exists to detect. Defaulting to alpine
    would mean the default target poisons the tool's own flagship check.
    """
    # A whole image with a {major} slot -- pgvector/pgvector:pg{major},
    # postgis/postgis:{major}-3.5 -- for a database whose extensions the
    # stock image does not carry. Restoring pagila into plain postgres:18
    # loses its pgvector table, faithfully, and says so.
    if "{major}" in flavour:
        return flavour.format(major=major)
    return f"postgres:{major}{flavour}"


def bind_mount(source: pathlib.Path, target: str) -> list[str]:
    """A read-only bind mount. --mount, not -v: -v splits on ':', so a backup
    named `nightly-12:00.dump` could not be mounted. --mount reads its value
    as CSV, so a field holding a comma or a quote is quoted."""
    fields = ("type=bind", f"source={source}", f"target={target}", "readonly")
    return ["--mount", ",".join(
        '"' + f.replace('"', '""') + '"' if "," in f or '"' in f else f for f in fields)]


class Container:
    """A disposable, version-matched Postgres. Use as a context manager."""

    def __init__(self, major: str, dump: pathlib.Path | None = None,
                 flavour: str = "", ready_timeout: int = DEFAULT_READY_TIMEOUT):
        self.major = major
        self.image = image_for(major, flavour)
        self.dump = pathlib.Path(dump).resolve() if dump else None
        self.ready_timeout = ready_timeout
        self.name = CONTAINER_PREFIX + uuid.uuid4().hex[:12]
        self.password = secrets.token_urlsafe(24)
        finding.register_secret(self.password)
        self.started = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> Container:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.teardown()

    def _docker_run(self, network: bool = False) -> list[str]:
        """How every target starts: named and labelled, so teardown and
        `firedrill clean` find it, and sandboxed. `network` is only for a
        restore that has to fetch its backup."""
        return ["docker", "run", "-d", "--name", self.name, "--label", f"{LABEL}=1",
                *(UNPRIVILEGED if network else SANDBOX)]

    def _run_argv(self) -> list[str]:
        """The `docker run` command. A seam, so a subclass can start the same
        image a different way -- pitr.RecoveryContainer seeds PGDATA from a base
        backup instead of letting the entrypoint run initdb."""
        args = [
            *self._docker_run(),
            # Value omitted on purpose: docker reads it from our environment
            # instead of taking it through argv. See the module docstring.
            "-e", "POSTGRES_PASSWORD",
            "-e", "POSTGRES_INITDB_ARGS=--data-checksums",
        ]
        if self.dump is not None:
            args += bind_mount(self.dump, DUMP_PATH)
        args.append(self.image)
        return args

    def _secrets(self) -> dict[str, str]:
        """Variables `docker run` forwards by name (`-e NAME`) into the container."""
        return {"POSTGRES_PASSWORD": self.password}

    def start(self) -> None:
        # Marked started before `docker run`: a run that times out or fails
        # after creating the container still leaves one behind, and teardown
        # removes it by name.
        self.started = True
        # The whole environment, so DOCKER_HOST, DOCKER_CONTEXT and the TLS
        # settings reach `docker run` exactly as they reach every later
        # `docker exec`. Only the variables named with -e enter the container.
        result = _run(self._run_argv(), env={**os.environ, **self._secrets()})
        if result.returncode != 0:
            raise TargetError(
                f"could not start {self.image}: {(result.stderr or '').strip()}"
            )

    def wait_ready(self) -> None:
        """Block until Postgres answers, or say why it never did."""
        deadline = time.monotonic() + self.ready_timeout
        last = ""
        while time.monotonic() < deadline:
            # Over TCP, deliberately. During initdb the official entrypoint runs a
            # temporary server with `listen_addresses=''` (docker-entrypoint.sh,
            # docker_temp_server_start) to execute init scripts, then stops it and
            # starts the real one. A unix-socket probe answers "ready" during that
            # window, so a restore could begin against a server that is about to be
            # shut down -- an intermittent failure that would look like a corrupt
            # dump. TCP cannot reach the temp server, so it only says yes once.
            probe = self.exec(
                ["pg_isready", "-U", "postgres", "-h", "127.0.0.1", "-q"], timeout=30
            )
            if probe.returncode == 0:
                return
            last = (probe.stderr or probe.stdout or "").strip()
            # A container that died will never become ready; fail now rather
            # than spending the full timeout on a corpse.
            if not self.running():
                raise TargetError(
                    f"{self.image} exited before accepting connections.\n{self.logs()}"
                )
            time.sleep(0.5)
        raise TargetError(
            f"{self.image} did not accept connections within {self.ready_timeout}s. "
            f"Last probe: {last}\n{self.logs()}"
        )

    def running(self) -> bool:
        result = _run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.name], timeout=30
        )
        return result.returncode == 0 and result.stdout.strip() == "true"

    def logs(self, tail: int = 20) -> str:
        result = _run(["docker", "logs", "--tail", str(tail), self.name], timeout=30)
        return finding.redact((result.stdout or "") + (result.stderr or ""))

    def teardown(self) -> None:
        if not self.started:
            return
        _run(["docker", "rm", "-f", "-v", self.name], timeout=120)
        self.started = False

    # -- use ---------------------------------------------------------------

    def exec(self, argv: list[str], timeout: float | None = 3600, user: str = "postgres"):
        """Run a command inside the container, as postgres unless told otherwise.

        `user="root"` exists for one reason: reading the mounted dump. pg_dump
        writes a -Fd directory with mode 700, and a -Fc file is often 600, both
        owned by whoever ran it. The postgres user inside this container is a
        different uid, so on Linux it frequently cannot read the backup at all
        -- measured: a directory dump restored ZERO tables on a CI runner while
        working on macOS, where Docker Desktop's file sharing hides the
        mismatch.

        Only the client that reads the mount runs as root. It is a client, not
        the server; the container is disposable, has no published port, and the
        mount is read-only.
        """
        return _run(["docker", "exec", "-u", user, self.name, *argv],
                    timeout=timeout)

    def sql(self, statement: str, database: str = "postgres", timeout: int = 300):
        return self.exec(
            ["psql", "-U", "postgres", "-d", database, "-tAc", statement],
            timeout=timeout,
        )


def orphans() -> list[str]:
    """Containers this tool left behind, findable by label."""
    result = _run(
        ["docker", "ps", "-aq", "--filter", f"label={LABEL}=1", "--format", "{{.Names}}"],
        timeout=60,
    )
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.split() if line]


def clean() -> list[str]:
    removed = []
    for name in orphans():
        if _run(["docker", "rm", "-f", "-v", name], timeout=120).returncode == 0:
            removed.append(name)
    return removed
