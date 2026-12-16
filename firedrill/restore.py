"""Run the restore inside the target container and read what it actually said.

The premise here is that `pg_restore`'s exit code is one bit and a
restore can fail in many more ways than that. Everything below was written
against measured output rather than recollection; the transcripts are pinned
in tests/test_firedrill.py.

What the measurements showed (PostgreSQL 16 and 18, custom format):

    healthy dump            exit 0, empty stderr
    role missing on target  exit 1, 'error: could not execute query: ERROR:
                            role "appuser" does not exist', then
                            'warning: errors ignored on restore: 1'
    truncated mid-data      exit 1, 'error: could not read from input file:
                            end of file'

These are often described as surfacing "as pg_restore *warnings* with a zero
exit code". For custom-format archives they do not --
the exit code was 1 in every broken case measured. The exit code is still not
sufficient, for two reasons that survive that correction:

  * It is one bit. It says something broke, never what, and "role absent" and
    "archive truncated" need different findings and different fixes.
  * A non-zero exit tells you nothing about severity. Treating every non-zero
    exit as a hard failure is how a tool starts crying wolf, and §8 is explicit
    that a false positive costs exactly what a false negative costs.

So firedrill uses both signals and says which one fired: stderr classifies,
the exit code is a backstop that guarantees an unrecognised failure can never
be read as success.
"""

from __future__ import annotations

import dataclasses
import re
import secrets
import shlex
import time

from .finding import Finding

# The database the archive is restored into. Named, not the default, so a
# restore that silently lands nowhere is visible.
TARGET_DB = "firedrill_restore"

# (pattern, rule, severity, fix). First match wins, so specific patterns come
# before the catch-alls at the bottom.
PATTERNS: list[tuple[re.Pattern, str, str, str]] = [
    (
        re.compile(r"could not read from input file|premature end|unexpected end of file",
                   re.I),
        "ARCHIVE_TRUNCATED", "critical",
        "The archive is incomplete. The backup job most likely ran out of disk or "
        "was killed. Check the writer's exit status and free space at write time -- "
        "pg_dump can exit 0 having written a short file.",
    ),
    (
        re.compile(r'role "([^"]+)" does not exist', re.I),
        "ROLE_ABSENT", "high",
        "Create the role on the restore target before restoring, or restore with "
        "--no-owner. Ownership silently defaulting to the restoring user changes "
        "who can read the data.",
    ),
    (
        re.compile(r'extension "([^"]+)" is not available|'
                   r"could not open extension control file|"
                   r'required extension "([^"]+)"', re.I),
        "EXTENSION_ABSENT", "high",
        "The extension's binaries are missing from the restore image. In a real "
        "recovery you would not have them either. Install it in the target image "
        "or the objects depending on it will not come back.",
    ),
    (
        re.compile(r"out of memory|no space left on device|disk full", re.I),
        "RESTORE_RESOURCE", "critical",
        "The restore target ran out of a resource. The result is incomplete "
        "regardless of what else this run reports.",
    ),
    (
        re.compile(r"could not execute query|could not create|could not connect", re.I),
        "RESTORE_ERROR", "high",
        "A statement in the archive failed to apply. The restored database is "
        "missing whatever that statement was creating.",
    ),
]

_ERROR_LINE = re.compile(r"^pg_restore:\s*(?:\[[^\]]*\]\s*)?error:\s*(.*)$", re.I)
_WARNING_LINE = re.compile(r"^pg_restore:\s*(?:\[[^\]]*\]\s*)?warning:\s*(.*)$", re.I)
_IGNORED_SUMMARY = re.compile(r"errors ignored on restore:\s*(\d+)", re.I)


@dataclasses.dataclass
class RestoreResult:
    exit_code: int
    seconds: float
    stderr: str
    errors_ignored: int
    findings: list[Finding]


def classify(line: str) -> tuple[str, str, str] | None:
    """(rule, severity, fix) for a message, or None if nothing matches."""
    for pattern, rule, severity, fix in PATTERNS:
        if pattern.search(line):
            return rule, severity, fix
    return None


def parse_stderr(stderr: str, exit_code: int) -> tuple[list[Finding], int]:
    """Turn pg_restore's stderr into findings. Pure -- no container needed.

    Kept free of subprocess calls on purpose: this is the logic most likely to
    break on a Postgres upgrade, and it is the part that has to be testable on
    a machine that cannot run Linux containers at all.
    """
    findings: list[Finding] = []
    errors_ignored = 0
    seen: set[tuple[str, str]] = set()

    for raw in (stderr or "").splitlines():
        line = raw.strip()
        if not line:
            continue

        summary = _IGNORED_SUMMARY.search(line)
        if summary:
            errors_ignored = int(summary.group(1))
            continue

        error = _ERROR_LINE.match(line)
        match = error or _WARNING_LINE.match(line)
        if match is None:
            continue

        message = match.group(1).strip()
        hit = classify(message)
        if hit:
            rule, severity, fix = hit
        elif error:
            rule, severity, fix = (
                "RESTORE_ERROR", "high",
                "pg_restore reported an error firedrill does not recognise. Treated "
                "as a failure rather than ignored -- an unrecognised error is not a "
                "safe one.",
            )
        else:
            rule, severity, fix = (
                "RESTORE_WARNING", "medium",
                "pg_restore warned about something. Warnings here are findings, not "
                "noise; confirm the restored object set is what you expect.",
            )

        # One finding per distinct problem. A 40-table restore failing the same
        # way 40 times is one finding with the count, not 40 lines of report.
        key = (rule, message[:120])
        if key in seen:
            continue
        seen.add(key)
        findings.append(
            Finding(stage="restore", rule=rule, severity=severity,
                    message=message, fix=fix, evidence=line)
        )

    # The backstop. A non-zero exit that produced nothing we could classify must
    # never come out looking like a clean run.
    if exit_code != 0 and not findings:
        findings.append(Finding(
            stage="restore", rule="RESTORE_FAILED", severity="critical",
            message=f"pg_restore exited {exit_code} without a message firedrill "
                    f"could classify.",
            fix="Read the captured stderr below. This is reported as a failure "
                "because an unexplained non-zero exit is not evidence of success.",
            evidence=(stderr or "").strip() or "(no stderr captured)",
        ))

    # And the inverse: errors
    # present while the process claims success.
    if exit_code == 0 and (findings or errors_ignored):
        findings.append(Finding(
            stage="restore", rule="EXIT_CODE_LIED", severity="high",
            message=f"pg_restore exited 0 but reported {errors_ignored or len(findings)} "
                    f"problem(s) on stderr.",
            fix="Do not gate your backup pipeline on this exit code. This is the "
                "exact failure mode firedrill exists to catch.",
            evidence="",
        ))

    return findings, errors_ignored


# psql's own error format, measured on PostgreSQL 16:
#   psql:/firedrill/dump:48: ERROR:  role "appuser" does not exist
#   psql:<stdin>:48: ERROR:  ...        (when the dump is piped in, gzipped)
# psql prefixes `psql:<file>:<line>:` only when it knows a file name. Fed
# from a pipe it prints bare `ERROR:  ...` lines -- and the first version of
# this matched only the prefixed form, so a pipe-fed restore of pagila with
# dozens of failed statements reported exit 0. Both forms are accepted, and
# the restore passes `-f -` so the prefix (and line number) is there anyway.
_PSQL_LINE = re.compile(r"^(?:psql:[^:]*(?::\d+)?:\s*)?(ERROR|FATAL|WARNING):\s*(.*)$", re.I)

# psql in restricted mode refusing a backslash command, and a wrong
# \unrestrict key. Every pg_dump since the August 2025 releases opens with its
# own \restrict and closes with \unrestrict, both refused under the restore's
# key, so these are expected -- and a refused command left nothing unrestored.
_REFUSED = ("backslash commands are restricted; only \\unrestrict is allowed",
            "\\unrestrict: wrong key")


def parse_psql_stderr(stderr: str) -> list[Finding]:
    """Findings from psql restoring a plain-SQL dump. Pure, like
    parse_stderr, and with the same classification -- but no exit-code
    backstop: psql with ON_ERROR_STOP=0 exits 0 whatever happens (measured:
    a missing role, exit 0), so every error has to come from here.

    Non-psql lines count too: gunzip reports a cut-off .gz as
    "unexpected end of file" before psql ever sees the missing data.
    """
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for raw in (stderr or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _PSQL_LINE.match(line)
        if m and m.group(2).strip() in _REFUSED:
            continue
        if m:
            level, message = m.group(1).upper(), m.group(2).strip()
        elif line.lower().startswith(("gzip:", "gunzip:")):
            level, message = "ERROR", line
        else:
            continue
        hit = classify(message)
        if hit:
            rule, severity, fix = hit
        elif level == "WARNING":
            rule, severity, fix = (
                "RESTORE_WARNING", "medium",
                "psql warned while applying the dump. Warnings here are findings, "
                "not noise; confirm the restored object set is what you expect.")
        else:
            rule, severity, fix = (
                "RESTORE_ERROR", "high",
                "A statement in the dump failed to apply. psql carried on and "
                "exited 0, so nothing but this line records that the object it "
                "was creating is missing. A plain dump's header can be edited "
                "by hand; if statements fail on syntax or missing built-in "
                "functions, it needs a newer server -- pin one with --postgres.")
        key = (rule, message[:120])
        if key in seen:
            continue
        seen.add(key)
        findings.append(Finding(stage="restore", rule=rule, severity=severity,
                                message=message, fix=fix, evidence=line))
    return findings


def timed_out_finding(limit: float) -> Finding:
    """A restore stopped at its time limit proved nothing either way."""
    return Finding(
        stage="restore", rule="RESTORE_TIMED_OUT", severity="critical",
        message=f"the restore did not finish within {limit:.0f}s, so the backup "
                "could NOT be verified",
        fix="Raise restore_timeout (or --restore-timeout) above how long a real "
            "restore of this backup takes. A stopped restore is not a failed one: "
            "nothing about the backup was proved.",
        evidence="",
    )


def _timed_out_result(limit: float, seconds: float) -> RestoreResult:
    from .docker import TIMED_OUT
    return RestoreResult(exit_code=TIMED_OUT, seconds=seconds, stderr="",
                         errors_ignored=0, findings=[timed_out_finding(limit)])


class _Combined:
    """The outcome of several pg_restore passes, read as one."""

    def __init__(self, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = ""


def run_restore(container, jobs: int = 1, tier: str = "full",
                tables=(), plain: bool = False, gzipped: bool = False,
                timeout: float | None = None) -> RestoreResult:
    """Restore the mounted archive inside the container, and time it.

    `tier` is "full" or "fast". A fast run passes --schema-only, which
    restores every object and no rows. That makes the row-reading rungs
    meaningless rather than passing, which drill.py handles by marking them
    NOT RUN: a pass from a schema-only run must never look
    like a pass from a full one.
    """
    from .docker import DUMP_PATH, TimedOut

    created = container.exec(["createdb", "-U", "postgres", TARGET_DB], timeout=120)
    if created.returncode != 0:
        return RestoreResult(
            exit_code=created.returncode, seconds=0.0,
            stderr=created.stderr or "", errors_ignored=0,
            findings=[Finding(
                stage="restore", rule="TARGET_UNUSABLE", severity="critical",
                message=f"could not create the restore database {TARGET_DB}",
                fix="The container started but is not usable. This is reported as "
                    "a failure, not skipped.",
                evidence=(created.stderr or created.stdout or "").strip(),
            )],
        )

    if plain:
        return _restore_plain(container, gzipped, timeout)

    base = ["pg_restore", "-U", "postgres", "-d", TARGET_DB, "--no-password"]
    if jobs > 1:
        base += ["-j", str(jobs)]

    start = time.monotonic()

    def restore_pass(argv):
        # One limit for the whole restore, however many passes it takes.
        left = None if timeout is None else max(timeout - (time.monotonic() - start), 1)
        return container.exec(argv, timeout=left, user="root")

    if tier == "sample":
        # Two passes: every object, then rows for the named tables only. A
        # single pass cannot express "all the schema, some of the data".
        result = restore_pass(base + ["--schema-only", DUMP_PATH])
        stderr = result.stderr or ""
        worst_code = result.returncode
        for table in tables or ():
            if isinstance(result, TimedOut):
                break
            result = restore_pass(base + ["--data-only", "-t", table, DUMP_PATH])
            stderr += result.stderr or ""
            worst_code = worst_code or result.returncode
        if not isinstance(result, TimedOut):
            result = _Combined(worst_code, stderr)
    else:
        argv = list(base)
        if tier == "fast":
            argv.append("--schema-only")
        argv.append(DUMP_PATH)
        # As root: it is the step that reads the mounted backup, and the
        # postgres uid inside frequently cannot.
        result = restore_pass(argv)
    seconds = time.monotonic() - start
    if timeout is not None and isinstance(result, TimedOut):
        return _timed_out_result(timeout, seconds)

    findings, errors_ignored = parse_stderr(result.stderr or "", result.returncode)
    return RestoreResult(
        exit_code=result.returncode, seconds=seconds,
        stderr=result.stderr or "", errors_ignored=errors_ignored,
        findings=findings,
    )


def _can_restrict(container) -> bool:
    """Whether the image's psql has \\restrict: 13.22, 14.19, 15.14, 16.10,
    17.6, 18 and later. Asked of psql itself, not read off a version string."""
    return container.exec(["psql", "-U", "postgres", "-X", "-q",
                           "-c", "\\restrict probe", "-c", "\\unrestrict probe"],
                          timeout=60).returncode == 0


def _restore_plain(container, gzipped: bool, timeout: float | None = None) -> RestoreResult:
    """psql, not pg_restore: plain SQL is a script. ON_ERROR_STOP=0 so one
    failed statement doesn't hide every later one -- the same carry-on
    behaviour pg_restore has -- and -o /dev/null because the script's own
    SELECTs (set_config) print rows nobody needs. The exit code is then
    derived from the findings, since psql's own says nothing.

    A script can also run psql's own commands, and \\! runs a program. So
    psql runs as postgres, not root, and where it can, in restricted mode
    (PostgreSQL's fix for CVE-2025-8714) under a key the dump cannot know:
    every backslash command is refused. COPY data is not a command, and loads."""
    from .docker import DUMP_PATH, TimedOut

    argv = ["psql", "-U", "postgres", "-X", "-q", "-v", "ON_ERROR_STOP=0",
            "-o", "/dev/null", "-d", TARGET_DB]
    if _can_restrict(container):
        argv += ["-c", f"\\restrict {secrets.token_hex(16)}"]
    psql = shlex.join([*argv, "-f", "-"])
    reader = "gunzip -c" if gzipped else "cat"
    start = time.monotonic()
    # The reader runs as root, like every pg_restore call: it is the step that
    # reads the mounted backup, which the container's postgres uid often
    # can't. gosu -- what the image's own entrypoint steps down with -- then
    # hands the stream to psql as postgres.
    result = container.exec(["sh", "-c", f"{reader} {DUMP_PATH} | gosu postgres {psql}"],
                            timeout=timeout, user="root")
    seconds = time.monotonic() - start
    if timeout is not None and isinstance(result, TimedOut):
        return _timed_out_result(timeout, seconds)
    findings = parse_psql_stderr(result.stderr or "")
    failed = result.returncode != 0 or any(f.severity in ("high", "critical") for f in findings)
    if result.returncode != 0 and not findings:
        findings.append(Finding(
            stage="restore", rule="RESTORE_FAILED", severity="critical",
            message=f"psql exited {result.returncode} without a message firedrill could classify.",
            fix="Read the captured stderr below. An unexplained non-zero exit is "
                "not evidence of success.",
            evidence=(result.stderr or "").strip() or "(no stderr captured)"))
    return RestoreResult(exit_code=1 if failed else 0, seconds=seconds,
                         stderr=result.stderr or "", errors_ignored=0, findings=findings)


def smoke(container) -> tuple[list[Finding], dict]:
    """Prove the restored database answers questions, not just that a process exited.

    Counts only. Nothing here returns a row value.
    """
    findings: list[Finding] = []

    alive = container.sql("select 1", database=TARGET_DB)
    if alive.returncode != 0 or alive.stdout.strip() != "1":
        findings.append(Finding(
            stage="smoke", rule="SMOKE_FAILED", severity="critical",
            message="the restored database did not answer `select 1`",
            fix="The restore reported one thing and the database another. Trust "
                "this result over the restore's exit code.",
            evidence=(alive.stderr or alive.stdout or "").strip(),
        ))
        return findings, {}

    counted = container.sql(
        "select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace "
        "where c.relkind in ('r','p') and n.nspname not in "
        "('pg_catalog','information_schema')",
        database=TARGET_DB,
    )
    tables = int(counted.stdout.strip() or 0) if counted.returncode == 0 else -1

    if tables == 0:
        findings.append(Finding(
            stage="smoke", rule="EMPTY_RESTORE", severity="high",
            message="the restore completed but the database contains no user tables",
            fix="A dump of the wrong database, or of an empty one, restores "
                "perfectly. Check what the backup job was actually pointed at.",
            evidence="",
        ))
    elif tables < 0:
        findings.append(Finding(
            stage="smoke", rule="SMOKE_FAILED", severity="critical",
            message="could not count tables in the restored database",
            fix="The database accepted a connection but not a catalog query.",
            evidence=(counted.stderr or "").strip(),
        ))

    return findings, {"tables": tables}
