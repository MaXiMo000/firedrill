"""firedrill command line.

No --dsn and no --password, by design: /proc/*/cmdline is world-readable and
CI logs echo command lines. Neither is needed, because the only target it can
build is one it created itself.
"""

from __future__ import annotations

import argparse
import dataclasses
import pathlib
import sys

from . import __version__, config, docker, drill, report as reporting
from .config import parse_duration as _duration
from .finding import SEVERITIES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="firedrill",
        description="Restore a database backup -- PostgreSQL (pg_dump, pgBackRest, "
                    "WAL-G, PITR), MySQL, MariaDB or SQLite -- into a disposable "
                    "target and report whether it actually worked.",
    )
    parser.add_argument("--version", action="version",
                        version=f"firedrill {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="restore a dump and report")
    run.add_argument("dump", nargs="?",
                     help="the backup: a dump file or directory, or s3://bucket/key "
                          "(s3://bucket/prefix/ takes the newest object). Omit it "
                          "when firedrill.yml defines a source, or with --live.")
    run.add_argument("--live", metavar="ENV_VAR",
                     help="take a fresh pg_dump of a running database and drill "
                          "that. Give the NAME of the variable holding its URL, "
                          "e.g. --live DATABASE_URL; the URL never touches argv.")
    run.add_argument("--keep", metavar="DIR",
                     help="with --live: keep the fresh dump in DIR, so one "
                          "command takes a backup and proves it restores")
    run.add_argument("--json", metavar="PATH",
                     help="write the machine-readable report here ('-' for stdout, "
                          "which implies --quiet)")
    run.add_argument("--rto", metavar="DURATION",
                     help="recovery-time budget, e.g. 45m. Exceeding it is a "
                          "finding, not a crash.")
    run.add_argument("--restore-timeout", metavar="DURATION",
                     help="stop a restore that runs longer than this, e.g. 6h, "
                          "and report COULD NOT VERIFY (default: no limit)")
    run.add_argument("--fail-on", choices=SEVERITIES, default="high",
                     help="lowest severity that fails the run (default: high)")
    run.add_argument("--postgres", metavar="MAJOR",
                     help="override the major version read from the archive")
    run.add_argument("--image-flavour", default="",
                     help="suffix for the postgres image, e.g. '-alpine'. Not the "
                          "default: musl libc breaks collation comparisons.")
    run.add_argument("--image", metavar="TEMPLATE",
                     help="restore into this image instead of postgres:MAJOR, with "
                          "{major} filled in -- e.g. 'pgvector/pgvector:pg{major}' "
                          "when the database uses extensions the stock image lacks")
    run.add_argument("--ready-timeout", type=int,
                     default=docker.DEFAULT_READY_TIMEOUT,
                     help="seconds to wait for the container (default: %(default)s)")
    run.add_argument("--config", metavar="PATH",
                     help="firedrill.yml to read (default: one beside you, if "
                          "there is one)")
    run.add_argument("--no-config", action="store_true",
                     help="ignore any firedrill.yml that is lying around")
    run.add_argument("--write-reference", metavar="PATH",
                     help="write the restored catalog here as a structure "
                          "reference, instead of comparing against one. Commit "
                          "the result and review it like any other file.")
    run.add_argument("--tier", choices=config.ALL_TIERS,
                     help="how much to restore. `fast` is schema-only: the "
                          "row-reading checks then report NOT RUN, never a pass.")
    run.add_argument("--jobs", type=int, metavar="N",
                     help="parallel pg_restore workers (default: 1). Only "
                          "helps on a multi-core host restoring a large "
                          "custom or directory archive.")
    run.add_argument("--junit", metavar="PATH",
                     help="write a JUnit XML report here, for CI to display")
    run.add_argument("--history", metavar="PATH",
                     help="append this run to a history file, and measure it "
                          "against the last known-good run recorded there")
    run.add_argument("--quiet", action="store_true", help="suppress the table")

    drill_pitr = sub.add_parser(
        "pitr",
        help="recover a base backup to a timestamp and assert the boundary")
    drill_pitr.add_argument("--base", required=True, metavar="DIR",
                            help="the directory pg_basebackup produced")
    drill_pitr.add_argument("--wal", required=True, metavar="DIR",
                            help="the archived WAL segments")
    drill_pitr.add_argument("--target", required=True, metavar="TIMESTAMP",
                            help="recovery target, in UTC, e.g. "
                                 "'2026-08-25 12:30:16'")
    drill_pitr.add_argument("--config", metavar="PATH",
                            help="firedrill.yml holding the boundary checks")
    drill_pitr.add_argument("--no-config", action="store_true")
    drill_pitr.add_argument("--fail-on", choices=SEVERITIES, default="high")
    drill_pitr.add_argument("--image-flavour", default="")
    drill_pitr.add_argument("--ready-timeout", type=int,
                            default=docker.DEFAULT_READY_TIMEOUT)
    drill_pitr.add_argument("--json", metavar="PATH")
    drill_pitr.add_argument("--junit", metavar="PATH")
    drill_pitr.add_argument("--quiet", action="store_true")

    phys = sub.add_parser(
        "physical", help="restore a pgBackRest or WAL-G backup with the tool itself, and report")
    phys.add_argument("tool", choices=("pgbackrest", "walg"))
    phys.add_argument("--repo", metavar="DIR",
                      help="a local repository (mounted read-only). Omit it for a remote "
                           "one configured through PGBACKREST_* / WALG_* / AWS_* variables")
    phys.add_argument("--stanza", help="pgBackRest stanza (found automatically if there is one)")
    phys.add_argument("--backup", metavar="NAME",
                      help="a specific backup set or base backup (default: the newest)")
    phys.add_argument("--target", metavar="TIMESTAMP",
                      help="recover to this moment instead of replaying all archived WAL")
    phys.add_argument("--database", metavar="NAME",
                      help="where semantics checks run (default: the only database there is)")
    phys.add_argument("--postgres", metavar="MAJOR",
                      help="the major version; needed for a remote repository")
    phys.add_argument("--max-age", metavar="DURATION",
                      help="the newest backup must be younger than this, e.g. 26h")
    phys.add_argument("--image", metavar="TEMPLATE",
                      help="base image with a {major} slot, e.g. 'pgvector/pgvector:pg{major}'")
    phys.add_argument("--config", metavar="PATH")
    phys.add_argument("--no-config", action="store_true")
    phys.add_argument("--fail-on", choices=SEVERITIES, default="high")
    phys.add_argument("--ready-timeout", type=int, default=600,
                      help="seconds to wait for restore and WAL replay (default: %(default)s)")
    phys.add_argument("--json", metavar="PATH")
    phys.add_argument("--junit", metavar="PATH")
    phys.add_argument("--quiet", action="store_true")

    for parser_ in (run, drill_pitr, phys):
        parser_.add_argument(
            "--notify", metavar="ENV_VAR",
            help="POST the verdict to the webhook URL held in this variable (Slack, "
                 "Discord, Mattermost, or any endpoint). The name, never the URL: a "
                 "webhook URL is a credential")
        parser_.add_argument("--notify-on", choices=("fail", "always"), default="fail",
                             help="when to notify (default: fail -- including COULD NOT VERIFY)")

    sub.add_parser("clean", help="remove containers left behind by a crash")
    sub.add_parser("doctor", help="check the environment before trusting a run")
    sub.add_parser("demo", help="drill a sample backup and a cut-off copy of it, "
                                "no backup of your own needed")
    return parser


def _load_config(args):
    """The config, or a ConfigError. Shared by `run` and `pitr`."""
    if getattr(args, "no_config", False):
        return config.DEFAULT
    if getattr(args, "config", None):
        return config.load(args.config)
    found = config.find()
    if found and not args.quiet:
        print(f"using {found}")
    return config.load(found) if found else config.DEFAULT


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # A report on stdout has to be all that is on stdout, or nothing can parse it.
    if getattr(args, "json", None) == "-":
        args.quiet = True

    if args.command == "clean":
        usable, why = docker.docker_available()
        if not usable:
            print(f"docker is not usable: {why}", file=sys.stderr)
            return 1
        removed = docker.clean()
        print(f"removed {len(removed)} container(s)"
              + (": " + ", ".join(removed) if removed else ""))
        return 0

    if args.command == "demo":
        from . import demo
        return demo.run()

    if args.command == "doctor":
        checks = drill.doctor_checks()
        for name, ok, detail in checks:
            print(f"[{'ok  ' if ok else 'FAIL'}] {name:<20} {detail}")
            fix = "" if ok else drill.doctor_fix(name, detail)
            if fix:
                print(f"       {'fix:':<20} {fix}")
        return 0 if all(ok for _, ok, _ in checks) else 1

    # An explicitly named config that cannot be read is a hard error. Falling
    # back to defaults would run a weaker set of checks than the user asked
    # for and still print a pass.
    try:
        cfg = _load_config(args)
        if args.command == "physical":
            if args.image and "{major}" not in args.image:
                raise config.ConfigError("--image needs a {major} slot")
            result = drill.run_physical(
                args.tool, repo=args.repo, stanza=args.stanza, backup=args.backup,
                target=args.target, database=args.database, cfg=cfg,
                flavour=args.image or cfg.image or "", pin_major=args.postgres,
                max_age=_duration(args.max_age) if args.max_age else None,
                fail_on=args.fail_on, ready_timeout=args.ready_timeout)
            return _emit(result, args)
        if args.command == "pitr":
            result = drill.run_pitr(
                args.base, args.wal, args.target, cfg=cfg,
                flavour=args.image_flavour, fail_on=args.fail_on,
                ready_timeout=args.ready_timeout)
            return _emit(result, args)
        if args.history:
            cfg = dataclasses.replace(cfg, history_path=pathlib.Path(args.history))
        if args.tier:
            cfg = dataclasses.replace(cfg, tier=args.tier)
            if args.tier not in config.IMPLEMENTED_TIERS:
                raise config.ConfigError(
                    f"tier {args.tier!r} is not implemented yet; "
                    f"available: {', '.join(config.IMPLEMENTED_TIERS)}")
        if args.restore_timeout:
            cfg = dataclasses.replace(cfg, restore_timeout=config.parse_timeout(
                args.restore_timeout, "--restore-timeout"))
        if args.jobs is not None:
            # `if args.jobs:` would treat --jobs 0 as "not passed" -- 0 is
            # falsy, and that is exactly the value most worth catching here.
            if args.jobs < 1:
                raise config.ConfigError(f"--jobs must be a positive integer, got {args.jobs}")
            cfg = dataclasses.replace(cfg, jobs=args.jobs)
        if args.image and "{major}" not in args.image:
            raise config.ConfigError(
                "--image needs a {major} slot, e.g. 'pgvector/pgvector:pg{major}' -- "
                "a fixed tag would restore every dump into one version")
        cfg, args.dump = _resolve_source(cfg, args)
    except config.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    result = drill.run(
        args.dump,
        cfg=cfg,
        write_reference=args.write_reference,
        flavour=args.image or cfg.image or args.image_flavour,
        rto_budget=_duration(args.rto) if args.rto else None,
        fail_on=args.fail_on,
        pin_major=args.postgres,
        ready_timeout=args.ready_timeout,
    )

    return _emit(result, args)


def _resolve_source(cfg, args):
    """One artefact, named exactly one way: a path, an s3:// URL, --live, or
    the config's source."""
    from . import sources
    if args.keep and not args.live:
        raise config.ConfigError("--keep only applies to --live")
    named = [n for n, given in (("a dump argument", args.dump), ("--live", args.live),
                                ("a source in firedrill.yml", cfg.source)) if given]
    if len(named) > 1:
        raise config.ConfigError(
            f"{' and '.join(named)} both name a backup. Give one -- guessing "
            "which backup was meant is the one thing a restore tool must not do.")
    if not named:
        raise config.ConfigError(
            "nothing to drill: give a dump path, an s3:// URL, --live ENV_VAR, "
            "or define `source:` in firedrill.yml")
    if args.live:
        return dataclasses.replace(cfg, source=config.Source(
            type="live", url_env=args.live, keep=args.keep)), None
    if args.dump:
        try:
            remote = sources.from_argument(args.dump)
        except sources.SourceError as exc:
            raise config.ConfigError(str(exc)) from None
        if remote:
            return dataclasses.replace(cfg, source=remote), None
    return cfg, args.dump


def _emit(result, args) -> int:
    if not args.quiet:
        print(reporting.human(result))
    if args.junit:
        with open(args.junit, "w", encoding="utf-8") as handle:
            handle.write(reporting.as_junit(result))
    if args.json:
        blob = reporting.as_json(result)
        if args.json == "-":
            print(blob)
        else:
            with open(args.json, "w", encoding="utf-8") as handle:
                handle.write(blob + "\n")
    if getattr(args, "notify", None):
        from . import notify
        try:
            notify.send(result, args.notify, args.notify_on)
        except notify.NotifyError as exc:
            # The drill's verdict stands; an alert that did not go out is said
            # loudly rather than swallowed, and fails the run.
            print(f"firedrill: could not notify: {exc}", file=sys.stderr)
            return result.exit_code or 1
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
