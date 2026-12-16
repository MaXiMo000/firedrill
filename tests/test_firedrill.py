"""Run: python tests/test_firedrill.py [--require-integration]

Two rules this suite exists to enforce, both learned the expensive way:

* Findings are asserted in BOTH directions. A false positive fails this build
  exactly as hard as a false negative. A DR tool that cries wolf gets muted,
  and a muted DR tool is worse than none because it still looks like coverage.

* A test that could not run is counted and named, never quietly absent. Pass
  --require-integration on a platform where the container tests must run
  (Linux CI) and the suite fails if any of them skipped. Otherwise "0 tests
  ran" and "all tests passed" are the same green, which is the failure this
  whole project is about.
"""

from __future__ import annotations

import dataclasses
import io
import itertools
import json
import time
import hashlib
import pathlib
import re
import subprocess
import sys
import tempfile
import types
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from firedrill import archive, config, docker, drill, report as reporting, restore
from firedrill.cli import _duration, build_parser
from firedrill.finding import (
    Finding, forget_secrets, redact, register_secret, should_fail, worst,
)

HERE = pathlib.Path(__file__).resolve().parent
CORPUS = HERE / "corpus"
HEADERS = HERE / "headers"

FAILURES: list[str] = []
SKIPPED: list[str] = []
CHECKS = [0]


class Skip(Exception):
    """Raised by a test that genuinely cannot run here."""


def check(label, got, expected):
    CHECKS[0] += 1
    if got != expected:
        FAILURES.append(f"  {label}\n    expected {expected!r}\n    got      {got!r}")


def check_true(label, got):
    check(label, bool(got), True)


def needs_docker():
    usable, why = docker.docker_available()
    if not usable:
        raise Skip(f"docker unavailable: {why}")


def corpus(name: str) -> pathlib.Path:
    """A fixture path, building the corpus on first use."""
    path = CORPUS / name
    if path.exists():
        return path
    needs_docker()
    import make_corpus
    make_corpus.build(CORPUS)
    if not path.exists():
        raise Skip(f"fixture {name} was not produced")
    return path


# ---------------------------------------------------------------- archive --
# The header layout was decoded from real dumps. These headers are committed
# so the parser stays covered on platforms that cannot run Linux containers.

def test_header_pg16():
    header = archive.read_header(HEADERS / "pg16.header")
    check("pg16 archive version", header.archive_version, (1, 15, 0))
    check("pg16 format", header.format_name, "custom")
    check("pg16 major", header.server_major, "16")


def test_header_pg18():
    header = archive.read_header(HEADERS / "pg18.header")
    check("pg18 archive version", header.archive_version, (1, 16, 0))
    check("pg18 major", header.server_major, "18")


def test_header_pg13_is_the_older_archive_format():
    """Archive 1.14, where compression is an Int rather than a single byte.

    That branch is the one the parser's own comment calls easy to get wrong,
    and it had no committed fixture -- so on any machine that cannot run Linux
    containers it was never exercised at all. PostgreSQL 13, 14 and 15 all
    write 1.14.
    """
    header = archive.read_header(HEADERS / "pg13.header")
    check("archive version", header.archive_version, (1, 14, 0))
    check("major", header.server_major, "13")
    check("format", header.format_name, "custom")
    # -1 is "default", and reading it as a byte would give 255.
    check("compression read as a signed Int, not a byte", header.compression, -1)


def test_header_compression_field_width_changed_at_1_15():
    """PG 15 and earlier write compression as an Int; 1.15+ writes one byte.

    Getting this wrong shifts every subsequent field and yields a plausible
    but wrong version string, so it is pinned rather than trusted.
    """
    header = archive.read_header(HEADERS / "pg16.header")
    check("1.15 reads gzip as a single byte", header.compression, 1)
    check("and the dbname still lands", header.dbname, "postgres")


def test_major_of():
    check("modern", archive.major_of("16.15 (Debian 16.15-1.pgdg13+2)"), "16")
    check("plain", archive.major_of("18.6"), "18")
    check("pre-10 keeps two components", archive.major_of("9.6.24"), "9.6")
    for bad in ("", None, "not a version"):
        try:
            archive.major_of(bad)
            FAILURES.append(f"  major_of({bad!r}) should have raised")
        except archive.ArchiveError:
            CHECKS[0] += 1


def test_truncated_header_is_an_error_not_a_guess():
    try:
        archive.parse_header(b"PGDMP\x01\x0f\x00\x04\x08\x01")
        FAILURES.append("  truncated header should raise ArchiveError")
    except archive.ArchiveError as exc:
        check("says where it ran out", "mid-header" in str(exc), True)


def test_plain_sql_is_rejected_with_a_useful_message():
    try:
        archive.parse_header(b"--\n-- PostgreSQL database dump\n--\nSET x=1;\n")
        FAILURES.append("  plain SQL should raise ArchiveError")
    except archive.ArchiveError as exc:
        check("names the magic", "PGDMP" in str(exc), True)
        check("suggests the cause", "plain-SQL" in str(exc), True)


_PLAIN = ("--\n-- PostgreSQL database dump\n--\n\n"
          "-- Dumped from database version 16.15 (Debian 16.15-1.pgdg13+2)\n"
          "-- Dumped by pg_dump version 16.15 (Debian 16.15-1.pgdg13+2)\n\n"
          "SET statement_timeout = 0;\n" + "COPY public.t (id) FROM stdin;\n" +
          "".join(f"{i}\n" for i in range(5000)) + "\\.\n\n"
          "--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict abc\n")


def test_plain_sql_header_version_and_completeness():
    import gzip
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        cases = {
            "whole.sql": (_PLAIN.encode(), True),
            "cut.sql": (_PLAIN.encode()[: len(_PLAIN) // 2], False),
            "whole.sql.gz": (gzip.compress(_PLAIN.encode()), True),
            "cut.sql.gz": (gzip.compress(_PLAIN.encode())[:200], False),  # cut inside the first 64 KB
        }
        for name, (data, complete) in cases.items():
            (d / name).write_bytes(data)
            h = archive.read_header(d / name)
            check(f"{name}: plain", h.format_name, "plain")
            check(f"{name}: version from the header comment", h.server_major, "16")
            check(f"{name}: complete", h.complete, complete)
            check(f"{name}: gzipped", h.gzipped, name.endswith(".gz"))
        (d / "noversion.sql").write_text(_PLAIN.replace("-- Dumped from database version", "-- (edited)"))
        check("a stripped version line is None, not a guess",
              archive.read_header(d / "noversion.sql").server_version, None)
        (d / "other.gz").write_bytes(gzip.compress(b"not a dump at all"))
        try:
            archive.read_header(d / "other.gz")
            FAILURES.append("  a gzip of something else should raise")
        except archive.ArchiveError as exc:
            check("says it is gzipped", "gzipped" in str(exc), True)


def test_psql_stderr_is_classified_like_pg_restore():
    """Transcripts measured on PostgreSQL 16 (psql -f, and piped from gunzip)."""
    got = restore.parse_psql_stderr(
        'psql:/firedrill/dump:48: ERROR:  role "appuser" does not exist\n'
        "psql:<stdin>:12: ERROR:  syntax error at or near \"x\"\n"
        "gzip: /firedrill/dump: unexpected end of file\n"
        'psql:/firedrill/dump:48: ERROR:  role "appuser" does not exist\n')
    check("rules", [f.rule for f in got], ["ROLE_ABSENT", "RESTORE_ERROR", "ARCHIVE_TRUNCATED"])
    check("a clean restore says nothing", restore.parse_psql_stderr(""), [])
    # Measured: `cat dump | psql` prints no `psql:<file>:<n>:` prefix at all.
    # pagila restored into the wrong major this way and reported exit 0.
    bare = restore.parse_psql_stderr(
        "ERROR:  function uuidv7() does not exist\n"
        "LINE 12:     uuid uuid DEFAULT uuidv7() NOT NULL\n"
        "HINT:  No function matches the given name and argument types.\n"
        'ERROR:  syntax error at or near "VIRTUAL"\n')
    check("bare psql errors from a pipe are findings",
          [f.rule for f in bare], ["RESTORE_ERROR", "RESTORE_ERROR"])


def test_backup_named_one_way_from_the_command_line():
    """s3:// on the command line, --live, a path, or the config -- exactly one."""
    import argparse
    from firedrill import cli, sources

    s = sources.from_argument("s3://bk/nightly/")
    check("trailing slash is a prefix", (s.type, s.bucket, s.prefix, s.key), ("s3", "bk", "nightly/", None))
    s = sources.from_argument("s3://bk/db/2026-09-26.dump")
    check("otherwise a key", (s.key, s.prefix), ("db/2026-09-26.dump", None))
    check("a path is not remote", sources.from_argument("backups/x.dump"), None)

    def resolve(dump=None, live=None, keep=None, cfg=config.DEFAULT):
        return cli._resolve_source(cfg, argparse.Namespace(dump=dump, live=live, keep=keep))

    cfg, dump = resolve(live="DATABASE_URL", keep="kept")
    check("--live becomes a live source", (cfg.source.type, cfg.source.url_env, cfg.source.keep, dump),
          ("live", "DATABASE_URL", "kept", None))
    for kwargs, label in (({}, "nothing named"), ({"dump": "x", "live": "V"}, "two named"),
                          ({"dump": "x", "keep": "k"}, "--keep without --live")):
        try:
            resolve(**kwargs)
            check(label, "accepted", "ConfigError")
        except config.ConfigError:
            pass


def test_image_template_for_extension_databases():
    """pagila needs pgvector; the stock image restores it minus one table."""
    check("stock image", docker.image_for("18"), "postgres:18")
    check("suffix still works", docker.image_for("16", "-bookworm"), "postgres:16-bookworm")
    check("template", docker.image_for("18", "pgvector/pgvector:pg{major}"), "pgvector/pgvector:pg18")
    try:
        config.loads("version: 1\ntarget:\n  image: pgvector/pgvector:pg18\n")
        check("a fixed tag is refused", "accepted", "ConfigError")
    except config.ConfigError:
        pass
    cfg = config.loads("version: 1\ntarget:\n  image: 'postgis/postgis:{major}-3.5'\n")
    check("config carries the template", cfg.image, "postgis/postgis:{major}-3.5")


# ---------------------------------------------------------------- physical --

# Copied from a real pgBackRest 2.59.1 repository (checksum line trimmed).
PGBACKREST_INFO = """[backrest]
backrest-format=5
backrest-version="2.59.1"

[backup:current]
20260926-202837F={"backrest-format":5,"backup-error":false,"backup-timestamp-start":1790454517,"backup-timestamp-stop":1790454536,"backup-type":"full"}

[db]
db-catalog-version=202307071
db-id=1
db-version="16"
"""


def test_physical_reads_the_backup_from_the_repository():
    """Major version and newest backup come from the repository itself, as
    they come from a dump header -- never from the host."""
    import tempfile
    from firedrill import physical
    with tempfile.TemporaryDirectory() as tmp:
        repo = pathlib.Path(tmp)
        (repo / "backup" / "demo").mkdir(parents=True)
        (repo / "backup" / "demo" / "backup.info").write_text(PGBACKREST_INFO)
        meta = physical.pgbackrest_backup(repo, None)
        check("stanza found", meta["stanza"], "demo")
        check("major from db-version", meta["major"], "16")
        check("newest set", meta["label"], "20260926-202837F")

        walg = repo / "basebackups_005"
        walg.mkdir()
        (walg / "base_000000010000000000000003_backup_stop_sentinel.json").write_text(
            '{"PgVersion":160015,"FinishTime":"2026-09-26T20:30:21.644694Z"}')
        meta = physical.walg_backup(repo, None)
        check("walg major from PgVersion", (meta["major"], meta["label"]),
              ("16", "base_000000010000000000000003"))

        # PITR picks the newest backup that finished before the target, and a
        # target before every backup is refused up front. CI showed why: with
        # no commit during the backup, Postgres recovered to a LATER moment.
        (walg / "base_000000010000000000000009_backup_stop_sentinel.json").write_text(
            '{"PgVersion":160015,"FinishTime":"2026-09-27T08:00:00Z"}')
        between = physical.parse_target("2026-09-27 01:00:00+00")
        check("the backup before the target", physical.walg_backup(repo, None, between)["label"],
              "base_000000010000000000000003")
        check("no target: the newest", physical.walg_backup(repo, None)["label"],
              "base_000000010000000000000009")
        for tool, fn in (("walg", lambda b: physical.walg_backup(repo, None, b)),
                         ("pgbackrest", lambda b: physical.pgbackrest_backup(repo, None, b))):
            try:
                fn(physical.parse_target("2020-01-01 00:00:00"))
                check(f"{tool}: a target before every backup is refused", "accepted", "TargetBeforeBackup")
            except physical.TargetBeforeBackup:
                pass


def test_physical_reads_walg_and_target_times_on_every_python():
    """WAL-G writes Go's RFC 3339 with trailing zeros trimmed, so a FinishTime
    has 1 to 9 fractional digits. Python 3.10's fromisoformat takes exactly 3
    or 6, and the WAL-G path crashed on '19:34:19.45172Z' there."""
    import datetime as dt
    from firedrill import physical
    utc = dt.timezone.utc
    india = dt.timezone(dt.timedelta(hours=5, minutes=30))
    for text, expected in (
        ("2026-11-30T19:34:19.45172Z", dt.datetime(2026, 11, 30, 19, 34, 19, 451720, utc)),
        ("2026-11-30T19:34:19.123456789Z", dt.datetime(2026, 11, 30, 19, 34, 19, 123456, utc)),
        ("2026-11-30T19:34:19Z", dt.datetime(2026, 11, 30, 19, 34, 19, tzinfo=utc)),
        ("2026-11-30 19:34:19.5+05:30", dt.datetime(2026, 11, 30, 19, 34, 19, 500000, india)),
        ("2026-11-30 19:34:19 +0530", dt.datetime(2026, 11, 30, 19, 34, 19, tzinfo=india)),
        ("2026-11-30 19:34:19-07", dt.datetime(2026, 11, 30, 19, 34, 19,
                                               tzinfo=dt.timezone(dt.timedelta(hours=-7)))),
        ("2026-11-30 19:34:19", dt.datetime(2026, 11, 30, 19, 34, 19, tzinfo=utc)),
    ):
        check(f"read {text!r}", physical.parse_target(text), expected)

    with tempfile.TemporaryDirectory() as tmp:
        walg = pathlib.Path(tmp) / "basebackups_005"
        walg.mkdir()
        sentinel = walg / "base_000000010000000000000003_backup_stop_sentinel.json"
        sentinel.write_text('{"PgVersion":170002,"FinishTime":"2026-11-30T19:34:19.45172Z"}')
        check("a 5-digit FinishTime is read", physical.walg_backup(pathlib.Path(tmp), None)["finished"],
              dt.datetime(2026, 11, 30, 19, 34, 19, 451720, utc))
        # Unreadable metadata is a backup that cannot be verified, not a traceback.
        for bad in ('{"PgVersion":170002}', '{"PgVersion":170002,"FinishTime":"yesterday"}',
                    '{"PgVersion":170002,"FinishTime":17}'):
            sentinel.write_text(bad)
            try:
                physical.walg_backup(pathlib.Path(tmp), None)
                check(f"refused: {bad}", "accepted", "PhysicalError")
            except physical.PhysicalError:
                check(f"refused: {bad}", "PhysicalError", "PhysicalError")


def test_physical_never_archives_into_the_repository_it_checks():
    """A restored data directory carries production's archive_command."""
    from firedrill import physical
    for tool in physical.TOOLS:
        script = physical.script_for(tool, repo=True, stanza="demo", backup=None, target=None)
        check(f"{tool}: server started with archive_mode=off", "postgres -c archive_mode=off" in script, True)
    try:
        physical.script_for("pgbackrest", repo=True, stanza="demo; rm -rf /", backup=None, target=None)
        check("an injected stanza is refused", "accepted", "PhysicalError")
    except physical.PhysicalError:
        pass
    try:
        physical.script_for("walg", repo=True, stanza=None, backup=None,
                            target="2026-01-01 00:00:00'; archive_command='x")
        check("an injected target is refused", "accepted", "PhysicalError")
    except physical.PhysicalError:
        pass


def test_physical_staleness_and_tool_errors_read_plainly():
    import datetime as dt
    from firedrill import physical
    now = dt.datetime(2026, 9, 27, tzinfo=dt.timezone.utc)
    stale = physical.age_finding(now - dt.timedelta(hours=30), 26 * 3600, now=now)
    check("stale", [f.rule for f in stale], ["BACKUP_STALE"])
    check("readable span", "30.0h" in stale[0].message and "26.0h" in stale[0].message, True)
    check("fresh", physical.age_finding(now - dt.timedelta(hours=2), 26 * 3600, now=now), [])
    check("pgBackRest's own reason", physical.tool_error(
        "2026 P00 ERROR: [029]: raised from local-1 protocol: zlib threw error: [-3] data error"),
        "[029]: raised from local-1 protocol: zlib threw error: [-3] data error")


def test_physical_restores_real_pgbackrest_and_walg_repositories():
    """Repositories made by pgBackRest and WAL-G themselves. Replaying all WAL
    brings back all three tables; recovering to the timestamp brings back the
    one before it and not the one after; a timestamp past the archive fails."""
    needs_docker()
    import make_physical
    built = make_physical.build(CORPUS / "physical")
    cfg = config.loads(
        "version: 1\nsemantics:\n"
        "  - name: before\n    sql: select count(*) from pg_class where relname = 'before_target'\n"
        "    expect: \"== 1\"\n"
        "  - name: after\n    sql: select count(*) from pg_class where relname = 'after_target'\n"
        "    expect: \"== 0\"\n")
    for tool, (repo, target) in built.items():
        full = drill.run_physical(tool, repo=repo)
        check(f"{tool}: full replay passes", full.ok, True)
        check(f"{tool}: all tables back", "shop: 3 table(s)" in full.stages[1].detail, True)
        pitr_run = drill.run_physical(tool, repo=repo, target=target, cfg=cfg)
        check(f"{tool}: recovered exactly to the boundary", pitr_run.ok, True)
        # A day past the archive's end -- not 2099: pgBackRest 2.59 answered a
        # 2099 target with [075], as if no backup preceded it (cause unconfirmed).
        import datetime as dt
        after = (dt.datetime.fromisoformat(target.replace("+00", "+00:00"))
                 + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S+00")
        late = drill.run_physical(tool, repo=repo, target=after)
        check(f"{tool}: a target past the archive fails", [f.rule for f in late.findings],
              ["PITR_TARGET_UNREACHED"])
        early = drill.run_physical(tool, repo=repo, target="2020-01-01 00:00:00+00")
        check(f"{tool}: a target before every backup says so", [f.rule for f in early.findings],
              ["PITR_TARGET_BEFORE_BACKUP"])
        check(f"{tool}: and that is a FAIL, not could-not-verify", early.verified, True)


# ------------------------------------------------------------------- mysql --

MYSQL_DUMP = """-- MySQL dump 10.13  Distrib 8.4.11, for Linux (x86_64)
--
-- Host: localhost    Database: shop
-- ------------------------------------------------------
-- Server version\t8.4.11

CREATE DATABASE /*!32312 IF NOT EXISTS*/ `shop`;
USE `shop`;
CREATE TABLE `orders` (`id` int NOT NULL AUTO_INCREMENT, `amount` int, PRIMARY KEY (`id`)) ENGINE=InnoDB;
INSERT INTO `orders` VALUES (1,10),(2,20),(3,30);
CREATE TABLE `customers` (`id` int NOT NULL, PRIMARY KEY (`id`)) ENGINE=InnoDB;
INSERT INTO `customers` VALUES (1),(2);

-- Dump completed on 2026-09-26 21:12:51
"""


def test_mysql_and_mariadb_dumps_are_recognised():
    import gzip
    import tempfile
    from firedrill import mysql
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        (tmp / "m.sql").write_text(MYSQL_DUMP)
        check("mysql", mysql.detect(tmp / "m.sql"),
              {"engine": "mysql", "version": "8.4", "gzipped": False, "complete": True})
        # MariaDB 11.x opens with a sandbox-mode line before its header.
        maria = ("/*M!999999\\- enable the sandbox mode */ \n-- MariaDB dump 10.19-11.4.13-MariaDB, "
                 "for debian-linux-gnu (x86_64)\n--\n-- Server version\t11.4.13-MariaDB-ubu2404\n"
                 "-- Dump completed on 2026-09-26 21:33:06\n")
        (tmp / "mdb.sql").write_text(maria)
        check("mariadb behind the sandbox line", (mysql.detect(tmp / "mdb.sql") or {}).get("engine"), "mariadb")
        check("its version", mysql.detect(tmp / "mdb.sql")["version"], "11.4")
        (tmp / "m.sql.gz").write_bytes(gzip.compress(MYSQL_DUMP.encode()))
        check("gzipped", mysql.detect(tmp / "m.sql.gz")["gzipped"], True)
        (tmp / "cut.sql").write_text(MYSQL_DUMP[:len(MYSQL_DUMP) // 2])
        check("no trailer is incomplete", mysql.detect(tmp / "cut.sql")["complete"], False)
        (tmp / "pg.sql").write_text("--\n-- PostgreSQL database dump\n--\n")
        check("a Postgres dump is not MySQL", mysql.detect(tmp / "pg.sql"), None)


def test_mysql_table_names_are_read_whole():
    """Split on whitespace, Northwind's `order details` reached CHECK TABLE as
    `shop`.`order and details`, and the check reported tables that do not exist."""
    from firedrill import mysql
    box = mysql.MySQLContainer("mysql", "8.4", pathlib.Path(__file__))
    asked = []

    def sql(statement, database="mysql", timeout=300):
        asked.append(statement)
        listed = statement.startswith("select concat")
        out = "`shop`.`order details`\n`shop`.`odd``name`\n" if listed else \
            "shop.order details\tcheck\tstatus\tOK\nshop.odd`name\tcheck\tstatus\tOK\n"
        return subprocess.CompletedProcess([], 0, out, "")

    box.sql = sql
    check("a clean check finds nothing", mysql.check_tables(box, ["shop"]), [])
    check("each name reaches CHECK TABLE whole", asked[-1],
          "check table `shop`.`order details`, `shop`.`odd``name`")


def test_integration_mysql_dump_restores_and_truncation_is_caught():
    """Against a real mysql:8.4. The truncated copy ends on a statement
    boundary, which the mysql client restores with exit 0 -- only the
    missing trailer says it is incomplete."""
    import tempfile
    needs_docker()
    with tempfile.TemporaryDirectory() as tmp:
        good = pathlib.Path(tmp) / "shop.sql"
        good.write_text(MYSQL_DUMP)
        cfg = config.loads("version: 1\nsemantics:\n  - name: orders\n"
                           "    sql: select count(*) from orders\n    expect: \"== 3\"\n")
        report = drill.run(good, cfg=cfg)
        check("mysql dump passes", (report.ok, [f.rule for f in report.findings]), (True, []))
        check("both tables back", "shop: 2 table(s)" in next(
            s for s in report.stages if s.name == "smoke").detail, True)
        cut = pathlib.Path(tmp) / "cut.sql"
        cut.write_text(MYSQL_DUMP.split("CREATE TABLE `customers`")[0])
        report = drill.run(cut)
        check("truncation caught", [f.rule for f in report.findings], ["ARCHIVE_TRUNCATED"])
        check("and it is a FAIL", (report.verified, report.ok), (True, False))


def test_notify_posts_the_verdict_to_a_real_webhook():
    """A real HTTP receiver on localhost. Failing and could-not-verify runs
    notify; a pass does not unless asked; the URL never reaches an error."""
    import http.server
    import os
    import threading
    from firedrill import notify
    got = []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204 if self.path == "/ok" else 500)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        os.environ["FD_HOOK"] = base + "/ok"
        failed = _blank_report(verified=True, findings=[Finding("restore", "ARCHIVE_TRUNCATED", "critical", "cut short")])
        check("a failure notifies", notify.send(failed, "FD_HOOK"), True)
        check("Slack and Discord both read it", (got[0]["text"] == got[0]["content"],
                                                  "ARCHIVE_TRUNCATED" in got[0]["text"]), (True, True))
        check("could-not-verify notifies", notify.send(_blank_report(verified=False), "FD_HOOK"), True)
        check("COULD NOT VERIFY is named", got[1]["text"].startswith("firedrill COULD NOT VERIFY"), True)
        passed = _blank_report(verified=True)
        check("a pass is quiet by default", notify.send(passed, "FD_HOOK"), False)
        check("unless asked", notify.send(passed, "FD_HOOK", "always"), True)
        os.environ["FD_HOOK"] = base + "/broken"
        try:
            notify.send(failed, "FD_HOOK")
            check("a refused webhook is an error", "sent", "NotifyError")
        except notify.NotifyError as exc:
            check("and the URL stays out of the message", base in str(exc), False)
    finally:
        server.shutdown()
        os.environ.pop("FD_HOOK", None)


def test_live_dsn_never_prints_the_password():
    import os
    from firedrill import finding, sources
    os.environ["FD_TEST_URL"] = "postgresql://app:s3cretpw@localhost:5433/shop"
    try:
        inside, shown = sources._live_dsn(config.Source(type="live", url_env="FD_TEST_URL"))
    finally:
        del os.environ["FD_TEST_URL"]
    check("loopback is the docker host inside the container", inside,
          "postgresql://app:s3cretpw@host.docker.internal:5433/shop")
    check("origin carries no credentials", shown, "postgres://localhost:5433/shop")
    check("password is redacted from any error", "s3cretpw" in finding.redact("auth failed s3cretpw"), False)
    finding.forget_secrets()


def test_absurd_string_length_is_rejected():
    """A corrupt length field is how a damaged header usually presents."""
    blob = b"PGDMP" + bytes([1, 15, 0, 4, 8, 1, 1]) + b"\x00\xff\xff\xff\x7f" * 12
    try:
        archive.parse_header(blob)
        FAILURES.append("  absurd length should raise")
    except archive.ArchiveError:
        CHECKS[0] += 1


def test_empty_and_missing_files():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        empty = pathlib.Path(tmp) / "e.dump"
        empty.write_bytes(b"")
        for path, word in ((empty, "empty"), (pathlib.Path(tmp) / "nope", "no such")):
            try:
                archive.read_header(path)
                FAILURES.append(f"  {path} should raise")
            except archive.ArchiveError as exc:
                check(f"{word} is explained", word in str(exc), True)


# ------------------------------------------------------- stderr classifier --
# Transcripts below are copied verbatim from measured pg_restore output on
# PostgreSQL 16 and 18. If a future release rewords these, these tests fail --
# which is the point.

ROLE_TRANSCRIPT = (
    'pg_restore: error: could not execute query: ERROR:  role "appuser" does not exist\n'
    "Command was: ALTER TABLE public.owned OWNER TO appuser;\n"
    "\n"
    "pg_restore: warning: errors ignored on restore: 1\n"
)
TRUNCATED_TRANSCRIPT = "pg_restore: error: could not read from input file: end of file\n"


def test_healthy_restore_produces_nothing():
    """The single most important assertion in the file."""
    findings, ignored = restore.parse_stderr("", 0)
    check("clean stderr, clean exit -> no findings", findings, [])
    check("and no ignored errors", ignored, 0)


def test_role_absent_is_classified():
    findings, ignored = restore.parse_stderr(ROLE_TRANSCRIPT, 1)
    check("rule", [f.rule for f in findings], ["ROLE_ABSENT"])
    check("severity", findings[0].severity, "high")
    check("ignored count is read from the summary", ignored, 1)


def test_truncation_is_classified():
    findings, _ = restore.parse_stderr(TRUNCATED_TRANSCRIPT, 1)
    check("rule", [f.rule for f in findings], ["ARCHIVE_TRUNCATED"])
    check("severity", findings[0].severity, "critical")


def test_unrecognised_error_still_fails():
    """An error we cannot classify must not become silence."""
    findings, _ = restore.parse_stderr(
        "pg_restore: error: something nobody has seen before\n", 1)
    check("falls back to RESTORE_ERROR", [f.rule for f in findings], ["RESTORE_ERROR"])


def test_nonzero_exit_with_no_stderr_is_never_a_pass():
    findings, _ = restore.parse_stderr("", 3)
    check("backstop fires", [f.rule for f in findings], ["RESTORE_FAILED"])
    check("severity", findings[0].severity, "critical")


def test_exit_zero_with_errors_is_caught():
    """Errors with exit 0. Measured exit codes were 1, but the guard stays:
    the tool must not depend on that remaining true."""
    findings, _ = restore.parse_stderr(ROLE_TRANSCRIPT, 0)
    check("both the cause and the lie are reported",
          sorted(f.rule for f in findings), ["EXIT_CODE_LIED", "ROLE_ABSENT"])


def test_warnings_are_findings_not_noise():
    findings, _ = restore.parse_stderr("pg_restore: warning: something odd\n", 0)
    rules = sorted(f.rule for f in findings)
    check("warning is reported", "RESTORE_WARNING" in rules, True)


def test_repeated_identical_errors_collapse():
    """A 40-table restore failing the same way is one finding, not 40 lines."""
    line = 'pg_restore: error: could not execute query: ERROR:  role "a" does not exist\n'
    findings, _ = restore.parse_stderr(line * 40, 1)
    check("deduplicated", len(findings), 1)


def test_different_errors_do_not_collapse():
    stderr = (
        'pg_restore: error: could not execute query: ERROR:  role "a" does not exist\n'
        'pg_restore: error: could not execute query: ERROR:  role "b" does not exist\n'
    )
    findings, _ = restore.parse_stderr(stderr, 1)
    check("two distinct roles, two findings", len(findings), 2)


def test_non_pg_restore_lines_are_ignored():
    """Container noise on the same stream must not manufacture findings."""
    findings, _ = restore.parse_stderr(
        "some unrelated line\nWARNING: this is not from pg_restore\n", 0)
    check("no findings from noise", findings, [])


# ---------------------------------------------------------------- finding --

def test_finding_field_set_is_locked():
    """Structural guarantee: no field exists that could hold a row or a secret.

    If someone adds `rows` or `password` to Finding, this fails before the
    reporters ever get a chance to print it.
    """
    names = [f.name for f in dataclasses.fields(Finding)]
    check("exact field set", names,
          ["stage", "rule", "severity", "message", "fix", "evidence"])


def test_finding_rejects_unknown_severity():
    try:
        Finding("s", "R", "catastrophic", "m")
        FAILURES.append("  unknown severity should raise")
    except ValueError:
        CHECKS[0] += 1


def test_redaction_removes_session_secrets():
    forget_secrets()
    register_secret("s3cret-token-value")
    f = Finding("s", "R", "high", "connecting with s3cret-token-value now")
    check("session secret gone", "s3cret-token-value" in f.message, False)
    check("marker present", "[redacted]" in f.message, True)
    forget_secrets()


def test_redaction_removes_uri_and_keyword_credentials():
    check("uri", redact("postgres://user:pw@host/db"), "postgres://[redacted]@host/db")
    check("keyword", redact("password=hunter2"), "password=[redacted]")
    check("pgpassword", redact("PGPASSWORD: abc123"), "PGPASSWORD: [redacted]")


def test_short_secrets_are_not_registered():
    """Registering 'x' would redact every x in every report."""
    forget_secrets()
    register_secret("ab")
    check("too short to register", redact("ab cd"), "ab cd")
    forget_secrets()


def test_evidence_is_capped():
    f = Finding("s", "R", "low", "m", evidence="x" * 9000)
    check("capped", len(f.evidence) <= 2100, True)
    check("says it was cut", f.evidence.endswith("[truncated]"), True)


def test_severity_helpers():
    findings = [Finding("s", "A", "medium", "m"), Finding("s", "B", "critical", "m")]
    check("worst", worst(findings), "critical")
    check("empty", worst([]), None)
    check("fails on high", should_fail(findings, "high"), True)
    check("medium-only does not trip critical",
          should_fail([Finding("s", "A", "medium", "m")], "critical"), False)


# ------------------------------------------------------------------ report --

def _blank_report(verified: bool, findings=()):
    return drill.Report(
        dump="d.dump", stages=[drill.Stage(n) for n in drill.STAGES],
        findings=list(findings), archive={}, verified=verified,
    )


def test_unverified_is_never_ok_even_with_no_findings():
    """The rule the whole tool is built on. A run that did not happen is not a pass."""
    report = _blank_report(verified=False)
    check("not ok", report.ok, False)
    check("non-zero exit", report.exit_code, 1)


def test_verified_and_clean_is_ok():
    report = _blank_report(verified=True)
    check("ok", report.ok, True)
    check("exit 0", report.exit_code, 0)


def test_verified_with_findings_is_not_ok():
    report = _blank_report(verified=True, findings=[Finding("s", "R", "high", "m")])
    check("not ok", report.ok, False)


def test_human_report_distinguishes_could_not_verify_from_fail():
    unverified = reporting.human(_blank_report(verified=False))
    failed = reporting.human(
        _blank_report(verified=True, findings=[Finding("s", "R", "high", "m")]))
    check("unverified wording", "COULD NOT VERIFY" in unverified, True)
    check("and is not called a failure", "FAIL --" in unverified, False)
    check("failure wording", "FAIL --" in failed, True)


def test_a_stage_below_fail_on_reads_warn_not_fail():
    """pagila: an unpopulated matview is medium, the run PASSes, and the
    integrity line said [FAIL] directly above the PASS."""
    report = _blank_report(verified=True, findings=[Finding("integrity", "MATVIEW_UNPOPULATED", "medium", "m")])
    next(s for s in report.stages if s.name == "integrity").status = drill.FAILED
    text = reporting.human(report)
    check("warn, not FAIL", ("[warn] integrity" in text, "[FAIL] integrity" in text), (True, False))
    report.findings[0] = Finding("integrity", "SEQUENCE_BEHIND", "high", "m")
    check("a failing finding still reads FAIL", "[FAIL] integrity" in reporting.human(report), True)


def test_human_report_marks_stages_that_did_not_run():
    text = reporting.human(_blank_report(verified=False))
    check("not-run stages are visible", "----" in text, True)


def test_human_report_renders_every_stage_status():
    """A KeyError here took out `firedrill run` on its default path -- no
    config means two rungs are 'not configured', and the reporter had no mark
    for it. The report is how every other failure gets communicated, so it is
    the last thing that may crash."""
    report = _blank_report(verified=True)
    statuses = [drill.OK, drill.FAILED, drill.NOT_RUN, drill.NOT_CONFIGURED,
                "an unrecognised status"]
    for stage, status in zip(report.stages, statuses):
        stage.status = status
    text = reporting.human(report)
    check("not configured is marked", "n/a" in text, True)
    check("an unknown status stays visible instead of crashing",
          "????" in text, True)


def test_human_report_prints_what_was_suppressed_and_why():
    """A green run must always show what was set aside to make it green."""
    report = _blank_report(verified=True)
    report.suppressed = [{"rule": "COLLATION_MISMATCH", "severity": "high",
                          "reason": "alpine vs debian, tracked in DR-114",
                          "message": "m"}]
    text = reporting.human(report)
    check("names the rule", "COLLATION_MISMATCH" in text, True)
    check("and prints the written reason", "DR-114" in text, True)


def test_report_json_round_trips():
    report = _blank_report(verified=True, findings=[Finding("s", "R", "low", "m")])
    parsed = json.loads(reporting.as_json(report))
    check("verified", parsed["verified"], True)
    check("stage count", len(parsed["stages"]), len(drill.STAGES))
    check("finding survives", parsed["findings"][0]["rule"], "R")


def test_report_never_prints_a_registered_secret():
    forget_secrets()
    register_secret("container-password-xyz")
    report = _blank_report(
        verified=True,
        findings=[Finding("s", "R", "high", "used container-password-xyz",
                          evidence="container-password-xyz")])
    for name, text in (("human", reporting.human(report)),
                       ("json", reporting.as_json(report))):
        check(f"{name} output is clean", "container-password-xyz" in text, False)
    forget_secrets()


# --------------------------------------------------------------------- cli --

def test_cli_exposes_no_credential_or_dsn_flags():
    """/proc/*/cmdline is world-readable and CI logs echo commands."""
    help_text = _help_of(build_parser())
    for banned in ("--dsn", "--password", "--pgpassword", "--conn"):
        check(f"{banned} is absent", banned in help_text, False)


def _help_of(parser) -> str:
    out = io.StringIO()
    parser.print_help(out)
    for action in parser._subparsers._group_actions[0].choices.values():
        action.print_help(out)
    return out.getvalue()


def test_cli_default_image_is_not_alpine():
    """Alpine is musl; restoring a glibc dump into it breaks collation, which is
    the silent corruption the project exists to detect."""
    check("default image", docker.image_for("16"), "postgres:16")
    check("flavour is opt-in", docker.image_for("16", "-alpine"), "postgres:16-alpine")


def test_duration_parsing():
    check("seconds", _duration("90"), 90.0)
    check("s", _duration("90s"), 90.0)
    check("m", _duration("45m"), 2700.0)
    check("h", _duration("2h"), 7200.0)


def test_cli_run_on_missing_file_fails_loudly():
    from firedrill.cli import main
    code = main(["run", str(HERE / "definitely-not-here.dump"), "--quiet"])
    check("non-zero", code, 1)


def test_cli_jobs_flag_is_validated_before_any_restore_is_attempted():
    """A bad --jobs must fail as a config error (exit 2), the same as a bad
    value in firedrill.yml would -- not reach restore.py and fail as
    something that looks like a broken backup."""
    from firedrill.cli import main
    code = main(["run", str(HERE / "definitely-not-here.dump"),
                "--jobs", "0", "--quiet"])
    check("config error, not a restore failure", code, 2)


def test_doctor_checks_the_things_run_assumes_and_never_reports():
    """`run` reports precisely why a restore failed once it starts. `doctor`
    is for the failure before that -- no Docker, no disk, no writable temp --
    which a first-time user otherwise meets as a bare traceback and nothing
    else to read."""
    checks = drill.doctor_checks()
    names = {name for name, _, _ in checks}
    for expected in ("docker", "DOCKER_HOST", "scratch disk space", "scratch dir writable",
                      "firedrill.yml"):
        check(f"doctor checks {expected}", expected in names, True)
    # This sandbox's own temp dir is real and writable -- if it were not,
    # every other integration test above would already be failing.
    check("scratch dir writable here",
          dict((n, ok) for n, ok, _ in checks)["scratch dir writable"], True)


def test_doctor_says_how_to_fix_each_failure():
    def fix(name, detail, platform=sys.platform, docker_host=""):
        return drill.doctor_fix(name, detail, platform, docker_host)
    check("docker missing", "get-docker" in fix("docker", "the `docker` command is not on PATH"), True)
    check("daemon down on linux", "systemctl" in fix("docker", "cannot connect", "linux"), True)
    check("daemon down on windows", "Docker Desktop" in fix("docker", "cannot connect", "win32"), True)
    # Starting the local daemon does nothing for a DOCKER_HOST pointing elsewhere.
    check("daemon down behind DOCKER_HOST", "unset DOCKER_HOST" in fix(
        "docker", "cannot connect", "linux", "tcp://docker:2375"), True)
    check("a malformed DOCKER_HOST", "tcp://HOST:PORT" in fix("DOCKER_HOST", "'docker:2375'"), True)
    check("windows containers", "Linux containers" in fix(
        "docker", "the docker daemon is in windows-container mode"), True)
    check("socket permission", "usermod" in fix(
        "docker", "permission denied while trying to connect"), True)
    check("disk on windows names TEMP", "TEMP" in fix("scratch disk space", "0.1 GiB free", "win32"), True)
    check("config", "--no-config" in fix("firedrill.yml", "bad key"), True)


def test_doctor_names_the_daemon_docker_host_points_at():
    """Rootless Docker and docker-in-docker CI are where firedrill most often
    talks to a daemon other than the one the user pictures."""
    check("unset", drill._docker_host_check(""), ("DOCKER_HOST", True, "not set: the local daemon"))
    rootless = drill._docker_host_check("unix:///run/user/1000/docker.sock")
    check("a socket", rootless, ("DOCKER_HOST", True, "unix:///run/user/1000/docker.sock"))
    name, ok, detail = drill._docker_host_check("tcp://docker:2375")
    check("docker-in-docker: the path must exist on that daemon",
          (ok, "path must exist there too" in detail), (True, True))
    for bad in ("docker:2375", "http://docker:2375"):
        check(f"{bad} is refused", drill._docker_host_check(bad)[1], False)


def test_json_to_stdout_is_all_that_is_on_stdout():
    """`--json -` is for a pipe into jq. The table, and the line naming the
    firedrill.yml it found, printed ahead of the JSON made it unparseable."""
    import contextlib
    from firedrill.cli import main
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        found = pathlib.Path(tmp) / "firedrill.yml"
        found.write_text("version: 1\n")
        out = io.StringIO()
        with mock.patch.object(config, "find", return_value=found), contextlib.redirect_stdout(out):
            code = main(["run", str(db), "--json", "-"])
    try:
        parsed = json.loads(out.getvalue())
    except ValueError:
        parsed = {"unparseable": out.getvalue()[:80]}
    check("stdout is one JSON document", (code, parsed.get("ok")), (0, True))


def test_command_output_is_decoded_as_utf8_on_every_platform():
    """A restore's output can hold any byte the dump does. Decoded with the
    platform default (cp1252 on Windows), one such byte returned no output."""
    text = "café → Łódź 日本"
    script = f"import sys; sys.stdout.buffer.write({text!r}.encode('utf-8') + b'\\x8d')"
    result = docker._run([sys.executable, "-c", script])
    check("utf-8 survives", result.stdout.startswith(text), True)
    check("an undecodable byte is replaced, not fatal", result.stdout.endswith("�"), True)


def test_cli_doctor_exit_code_matches_the_checks():
    from firedrill.cli import main
    ok = all(ok for _, ok, _ in drill.doctor_checks())
    check("doctor exit code", main(["doctor"]), 0 if ok else 1)


def test_a_scratch_dir_that_will_not_remove_is_reported_not_swallowed():
    """The old `shutil.rmtree(workdir, ignore_errors=True)` meant a leaked
    scratch directory -- and whatever it still held -- vanished with no trace
    anywhere in the report. No Docker needed: a missing dump fails before any
    container is touched, and cleanup still runs on that path."""
    import unittest.mock as mock
    with mock.patch("firedrill.drill.shutil.rmtree", side_effect=OSError("boom")):
        report = drill.run(str(HERE / "definitely-not-here.dump"))
    rules = {f.rule for f in report.findings}
    check("cleanup failure reported", "CLEANUP_FAILED" in rules, True)
    check("severity is low, not a restore failure",
          next(f.severity for f in report.findings if f.rule == "CLEANUP_FAILED"),
          "low")
    check("does not mask why the restore itself did not happen",
          len(rules) > 1, True)


# -------------------------------------------------------------- config ------

GOOD_CONFIG = """
version: 1
target:
  type: docker
tier: full
rto_budget: 45m
structure:
  reference: schema/production.sql
volume:
  tables:
    orders: {min_rows: 1}
semantics:
  - name: recent orders exist
    sql: SELECT count(*) FROM orders WHERE created_at > now() - interval '7 days'
    expect: "> 0"
ignore:
  - check: COLLATION_MISMATCH
    reason: "tracked in DR-114"
"""


def _rejects(label: str, text: str, expect_phrase: str = ""):
    """Assert a config is refused, and that the message explains why."""
    try:
        config.loads(text)
    except config.ConfigError as exc:
        if expect_phrase:
            check(f"{label}: message explains", expect_phrase in str(exc), True)
        return
    FAILURES.append(f"  {label}\n    expected ConfigError\n    got      accepted")


def test_config_reads_the_documented_example():
    """The other direction. A loader that rejects the documented example is
    exactly as broken as one that accepts nonsense."""
    cfg = config.loads(GOOD_CONFIG)
    check("tier", cfg.tier, "full")
    check("rto in seconds", cfg.rto_budget, 2700.0)
    # Compared as a path, not as a string: Windows renders the same Path as
    # 'schema\\production.sql', which is correct behaviour and a failing
    # string comparison. This is the sort of thing the Windows leg is for.
    check("reference", cfg.structure_reference,
          pathlib.Path("schema/production.sql"))
    check("per-table min_rows", cfg.volume_tables["orders"].min_rows, 1)
    check("one semantic check", len(cfg.semantics), 1)
    check("operator", cfg.semantics[0].op, ">")
    check("threshold", cfg.semantics[0].threshold, 0)
    check("ignore is recorded with its reason",
          cfg.ignore["COLLATION_MISMATCH"], "tracked in DR-114")


def test_config_semantic_check_evaluates_both_ways():
    cfg = config.loads(GOOD_CONFIG)
    rule = cfg.semantics[0]
    check("5 > 0 holds", rule.holds(5), True)
    check("0 > 0 does not", rule.holds(0), False)


def test_config_ignore_without_a_reason_is_an_error():
    """An unexplained suppression is a config error, not a warning."""
    _rejects("no reason key", """
version: 1
ignore:
  - check: COLLATION_MISMATCH
""", "no written reason")
    _rejects("blank reason", """
version: 1
ignore:
  - check: COLLATION_MISMATCH
    reason: "   "
""", "no written reason")


def test_config_unknown_key_is_an_error_not_a_warning():
    """A typo'd key that loads silently means a check the user believes is
    running is not running, and the run still goes green."""
    _rejects("misspelled top level", """
version: 1
volumes:
  tolerance: 10%
""", "unknown key")
    _rejects("misspelled nested", """
version: 1
volume:
  tolerence: 10%
""", "unknown key")


def test_config_expect_must_be_a_comparison_not_a_row():
    """Enforced by the schema: there is no way to write a check
    whose result is echoed verbatim."""
    for bad in ("the newest order", "SELECT email FROM app_user", "> ", "0"):
        _rejects(f"expect {bad!r}", f"""
version: 1
semantics:
  - name: x
    sql: select count(*) from t
    expect: "{bad}"
""", "comparison against a number")


def test_config_refuses_multiple_statements_in_one_check():
    _rejects("two statements", """
version: 1
semantics:
  - name: x
    sql: "select count(*) from t; drop table t"
    expect: "> 0"
""", "more than one statement")


def test_config_trailing_semicolon_is_fine():
    """One statement written with a terminator is not two statements. Refusing
    it would be a false positive, which costs what a false negative costs."""
    cfg = config.loads("""
version: 1
semantics:
  - name: x
    sql: "select count(*) from t;"
    expect: ">= 1"
""")
    check("accepted", len(cfg.semantics), 1)
    check("terminator stripped", cfg.semantics[0].sql.endswith("t"), True)


def test_config_unimplemented_tier_is_refused_not_silently_upgraded():
    """A report saying 'fast' when a full restore ran is a lie about what was
    verified, and so is the reverse. `sample` is still unbuilt, so it is still
    refused by name rather than quietly promoted to something that does run."""
    check("fast is implemented and loads", config.loads(
        "version: 1\ntier: fast\n").tier, "fast")
    _rejects("nonsense", "version: 1\ntier: turbo\n", "must be one of")
    check("sample is implemented and loads", config.loads(
        "version: 1\ntier: sample\nsample:\n  tables: [t]\n").tier, "sample")


def test_config_dsn_target_is_refused():
    _rejects("dsn", "version: 1\ntarget:\n  type: dsn\n", "did not create")


def test_config_jobs_defaults_to_one_and_validates():
    """Pins both the default and the validation so --jobs stays reachable."""
    check("default is 1", config.loads("version: 1\n").jobs, 1)
    check("a real value loads", config.loads("version: 1\njobs: 4\n").jobs, 4)
    _rejects("zero", "version: 1\njobs: 0\n", "positive integer")
    _rejects("negative", "version: 1\njobs: -1\n", "positive integer")
    _rejects("not an integer", "version: 1\njobs: 2.5\n", "positive integer")
    _rejects("a bool is not an integer here", "version: 1\njobs: true\n", "positive integer")


def test_config_version_must_be_stated():
    _rejects("missing", "tier: full\n", "version")
    _rejects("wrong", "version: 2\n", "version")


def test_config_empty_file_is_an_error():
    _rejects("empty", "\n", "empty")


def test_config_tolerance_now_that_history_gives_it_a_baseline():
    """A tolerance needs something to be tolerant *of*; history.json records
    it, so the key is read rather than refused."""
    cfg = config.loads(
        "version: 1\nvolume:\n  tolerance: 10%\n"
        "  tables:\n    orders: {tolerance: 50%}\n")
    check("global tolerance", cfg.volume_tolerance, 0.10)
    check("per-table overrides it", cfg.volume_tables["orders"].tolerance, 0.50)
    check("still refuses a bare number",
          config.parse_percent("50%"), 0.50)
    _rejects("bare number is still ambiguous",
             "version: 1\nvolume:\n  tolerance: 10\n", "ambiguous")


def test_config_empty_table_rule_is_an_error():
    _rejects("checks nothing", """
version: 1
volume:
  tables:
    orders: {}
""", "checks nothing")


def test_config_duplicate_semantic_names_are_refused():
    _rejects("same name twice", """
version: 1
semantics:
  - {name: x, sql: select 1, expect: "> 0"}
  - {name: x, sql: select 2, expect: "> 0"}
""", "ambiguous")


def test_version_is_declared_in_exactly_one_place():
    """A regression test for a version that drifted.

    __init__.py used to hardcode __version__ alongside pyproject.toml's
    `version =`. 0.1.1 was tagged with pyproject bumped and the literal left
    behind, so the wheel was version 0.1.1 and `firedrill --version` printed
    0.1.0. Only one CI step compared them.

    This asserts the property rather than the number: __init__.py must not
    contain a literal version at all, so the two cannot disagree again.
    """
    init = (HERE.parent / "firedrill" / "__init__.py").read_text(encoding="utf-8")
    literals = re.findall(r'__version__\s*=\s*["\']([0-9]+\.[0-9]+)', init)
    check(f"no hardcoded version in __init__.py (found {literals})", literals, [])
    check("it reads the installed distribution instead",
          "importlib.metadata" in init, True)

    declared = re.findall(r'^version\s*=\s*"([^"]+)"',
                          (HERE.parent / "pyproject.toml").read_text(encoding="utf-8"),
                          re.M)
    check("pyproject declares exactly one version", len(declared), 1)


def test_pyproject_table_ordering_cannot_swallow_the_urls():
    """A regression test for a bug no other test here could see.

    `urls.Source = ...` are bare keys in the [project] table. Opening
    [project.optional-dependencies] above them silently reparents them into
    it, and the package then fails to build -- while the whole suite still
    passes, because the suite imports the source tree and never builds it.

    Checked by string position rather than tomllib, which is 3.11+ and this
    project's floor is 3.10. A skip here would fail CI anyway, by design.
    """
    text = (HERE.parent / "pyproject.toml").read_text(encoding="utf-8")
    extras = text.find("[project.optional-dependencies]")
    check("the extras table exists", extras > 0, True)
    for key in ("urls.Source", "urls.Issues", "urls.Changelog"):
        position = text.find(key)
        check(f"{key} is declared", position > 0, True)
        check(f"{key} is above the extras table, not captured by it",
              position < extras, True)


def test_action_yml_passes_only_flags_the_cli_actually_has():
    """The GitHub Action and the CLI drift apart silently otherwise.

    A renamed flag would make the action fail at run time, in somebody else's
    nightly job, with a message about an unrecognised argument -- and the
    build would go red for a reason that has nothing to do with their backup.
    """
    import re
    text = (HERE.parent / "action.yml").read_text(encoding="utf-8")
    used = set()
    for line in text.splitlines():
        if "args+=(" in line:
            used.update(re.findall(r"--[a-z][a-z-]*", line))
    check("the action passes some flags", len(used) >= 5, True)

    # The action calls `run` or `physical`; each flag must exist in one.
    known = set()
    for command in ("run", "physical"):
        for action in build_parser()._subparsers._group_actions[0].choices[command]._actions:
            known.update(action.option_strings)
    missing = sorted(used - known)
    check(f"every flag exists in `firedrill run` or `physical` (missing: {missing})", missing, [])


def test_action_shell_scripts_are_valid_bash():
    """A syntax error in a composite action is discovered by whoever runs it,
    in their CI, not ours -- unless it is checked here.

    This also pins the heredoc inside it: `<<'PY'` needs its terminator at
    column zero, and YAML block-scalar stripping is what decides whether it
    lands there. Re-indenting the surrounding block would silently break it.
    """
    import shutil
    import yaml as yaml_module
    if shutil.which("bash") is None:
        raise Skip("bash is not on PATH")
    # Probe it before trusting it. On the Windows runners `bash` resolves to
    # the WSL stub, which exits 1 with EMPTY stderr for a perfectly valid
    # script -- so this check reported four failures that were entirely about
    # the instrument. A tool that cannot parse `:` cannot parse anything.
    probe = subprocess.run(["bash", "-n"], input=":\n",
                           capture_output=True, text=True)
    if probe.returncode != 0:
        raise Skip("`bash -n` cannot parse a trivial script here; not a real bash")

    action = yaml_module.safe_load(
        (HERE.parent / "action.yml").read_text(encoding="utf-8"))
    steps = [s for s in action["runs"]["steps"] if s.get("shell") == "bash"]
    check("the action has bash steps", len(steps) >= 3, True)
    for step in steps:
        result = subprocess.run(["bash", "-n"], input=step["run"],
                                capture_output=True, text=True)
        check(f"{step.get('name', '?')!r} parses",
              (result.returncode, result.stderr.strip()), (0, ""))

    drill_step = [s for s in steps if s.get("id") == "drill"][0]
    terminators = [l for l in drill_step["run"].splitlines() if l.strip() == "PY"]
    check("the heredoc terminator survives at column 0",
          terminators and terminators[0] == "PY", True)

    # Run it, with a stub firedrill: an input holding shell syntax arrives as
    # one argument and runs nothing.
    import os
    hostile = '"; touch pwned; echo "$(touch pwned2)'
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        stub = tmp / "firedrill"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args.txt\n')
        stub.chmod(0o755)
        env = {**{name: "" for name in drill_step["env"]},
               "INPUT_DUMP": hostile, "INPUT_FAIL_ON": "high",
               "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
               "GITHUB_OUTPUT": str(tmp / "output")}
        subprocess.run(["bash", "-c", drill_step["run"]], cwd=tmp, env=env,
                       capture_output=True, text=True)
        argv = (tmp / "args.txt").read_text().splitlines() if (tmp / "args.txt").exists() else None
        check("a hostile input is one argument", argv, ["run", hostile, "--fail-on", "high"])
        check("and runs nothing", sorted(p.name for p in tmp.glob("pwned*")), [])


def test_action_inputs_reach_scripts_only_through_env():
    """GitHub pastes `${{ inputs.x }}` into a script's text before bash parses
    it, so an input holding `"; curl ... | sh; "` would run as code. Every
    value reaches the scripts through the step's `env:` instead, as data."""
    import yaml as yaml_module
    action = yaml_module.safe_load(
        (HERE.parent / "action.yml").read_text(encoding="utf-8"))
    steps = action["runs"]["steps"]
    for step in steps:
        script, env = step.get("run", ""), step.get("env", {})
        check(f"{step['name']!r}: no expression in its script", "${{" in script, False)
        read = set(re.findall(r"\b((?:INPUT|DRILL)_[A-Z_]+)", script))
        check(f"{step['name']!r}: reads only variables its step sets", read - set(env), set())
    passed = {name for step in steps for value in step.get("env", {}).values()
              for name in re.findall(r"inputs\.([a-z-]+)", value)}
    check("every input reaches a script", set(action["inputs"]) - passed, set())


def test_ci_exercises_the_action_it_ships():
    """A workflow nobody runs is unverified. The action is the same kind of
    artefact, so the workflow that runs it is pinned here rather than hoped for."""
    import yaml as yaml_module
    ci = yaml_module.safe_load(
        (HERE.parent / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    check("there is a job for it", "action" in ci["jobs"], True)
    steps = ci["jobs"]["action"]["steps"]
    uses_local = [s for s in steps if s.get("uses") == "./"]
    check("it runs the action from this checkout", len(uses_local) >= 3, True)
    check("including a healthy backup", any(
        "healthy" in str(s.get("with", {}).get("dump", "")) for s in uses_local), True)
    check("and a broken one, which matters exactly as much", any(
        "truncated" in str(s.get("with", {}).get("dump", "")) for s in uses_local), True)


def test_example_workflows_parse_and_pin_their_intent():
    """A stranger copies these, so they must parse and say what they mean."""
    import yaml as yaml_module
    examples = sorted((HERE.parent / "examples").glob("*.yml"))
    check("examples exist", len(examples) >= 2, True)
    for path in examples:
        loaded = yaml_module.safe_load(path.read_text(encoding="utf-8"))
        check(f"{path.name} is valid yaml", isinstance(loaded, dict), True)
        check(f"{path.name} has jobs", "jobs" in loaded, True)
        # `on:` is the YAML 1.1 boolean True, which is a classic footgun and
        # worth pinning: if this ever parses as the string "on", the file was
        # quoted differently and the trigger may not be what it looks like.
        check(f"{path.name} declares a trigger", True in loaded or "on" in loaded, True)


def test_junit_distinguishes_skipped_from_passed():
    """Most CI dashboards colour skipped differently from passed, which is the
    one distinction this whole tool exists to preserve."""
    import xml.etree.ElementTree as ET
    report = _blank_report(verified=True)
    report.stages[0].status = drill.OK
    report.stages[1].status = drill.FAILED
    report.stages[2].status = drill.NOT_RUN
    report.stages[3].status = drill.NOT_CONFIGURED
    report.findings.append(Finding(report.stages[1].name, "R", "high", "m", "f"))

    root = ET.fromstring(reporting.as_junit(report))
    kinds = {c.get("name"): (c[0].tag if len(c) else "pass") for c in root}
    check("ok is a pass", kinds[report.stages[0].name], "pass")
    check("failed is a failure", kinds[report.stages[1].name], "failure")
    check("not run is skipped", kinds[report.stages[2].name], "skipped")
    check("not configured is skipped", kinds[report.stages[3].name], "skipped")


def test_junit_marks_an_unverified_run_as_failing():
    """'Could not verify' must not read as 'nothing to report'."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(reporting.as_junit(_blank_report(verified=False)))
    names = [c.get("name") for c in root]
    check("a verified case is added", "verified" in names, True)
    case = [c for c in root if c.get("name") == "verified"][0]
    check("and it fails", case[0].tag, "failure")


def test_history_records_no_data_from_inside_the_database():
    """A history file is the artefact of this tool most likely to be committed
    to a repo, so its field set is pinned exactly like Finding's."""
    from firedrill import history
    report = _blank_report(verified=True)
    report.row_counts = {"customer": 2000}
    entry = history._entry(report)
    check("field set", sorted(entry), [
        "at", "dump", "findings", "ok", "row_counts", "server_major",
        "server_version", "size_bytes", "stages", "tier", "total_seconds",
        "verified"])
    check("counts are aggregates", entry["row_counts"], {"customer": 2000})


def test_history_last_good_will_not_cross_tiers():
    """A fast run records no row counts and a sample run only some. Comparing
    a full run against either would invent a loss that never happened."""
    from firedrill import history
    entries = [
        {"ok": True, "verified": True, "tier": "full", "total_seconds": 10.0},
        {"ok": True, "verified": True, "tier": "fast", "total_seconds": 1.0},
        {"ok": False, "verified": True, "tier": "full", "total_seconds": 99.0},
    ]
    check("newest passing full run", history.last_good(entries, "full")["total_seconds"], 10.0)
    check("fast is matched separately", history.last_good(entries, "fast")["total_seconds"], 1.0)
    check("a failed run is never a baseline",
          history.last_good(entries, "full")["total_seconds"] != 99.0, True)
    check("nothing to compare against yet", history.last_good([], "full"), None)
    check("and trend says nothing rather than guessing",
          history.trend([], 5.0, "full"), "")


def test_site_is_self_contained_and_complete():
    """The showcase page is a deliverable, so it gets assertions too.

    Two properties worth pinning: it ships no JavaScript at all (a static page
    about verification should not ask anyone to run code to read it), and it
    still contains each section its navigation promises -- an anchor that
    scrolls nowhere is the cheapest possible broken link.
    """
    site = (HERE.parent / "site" / "index.html").read_text(encoding="utf-8")
    check("no script tags", "<script" in site.lower(), False)
    for anchor in ("problem", "ladder", "measured", "use"):
        check(f"#{anchor} exists", f'id="{anchor}"' in site, True)
        check(f"#{anchor} is linked", f'href="#{anchor}"' in site, True)


def test_site_quotes_only_rules_the_code_can_emit():
    """The page makes claims about this tool in the tool's own vocabulary. A
    rule name on the page that no code path emits is a lie in the shop window,
    and it is exactly the kind that survives because nobody re-reads marketing
    copy against the source."""
    site = (HERE.parent / "site" / "index.html").read_text(encoding="utf-8")
    # Every quoted ALL_CAPS token in the source, not just `rule="..."`:
    # restore.py's classifier table lists its rules positionally, so matching
    # only the keyword form reported three real rules as invented. The check
    # was wrong, not the page.
    known = set()
    for module in ("drill", "ladder", "restore", "sources"):
        source = (HERE.parent / "firedrill" / f"{module}.py").read_text(encoding="utf-8")
        known.update(re.findall(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"', source))
    check("the code emits rules to compare against", len(known) >= 15, True)

    quoted = set(re.findall(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b", site))
    invented = sorted(quoted - known)
    check(f"the page invents no rule names (found: {invented})", invented, [])
    check("and it does quote several real ones", len(quoted & known) >= 5, True)


def test_readme_yaml_examples_actually_load():
    """Config documentation that does not parse is worse than none: it costs a
    reader their time and their trust.

    The README also contains GitHub workflow snippets, which are yaml but not
    firedrill config. They are told apart by content rather than by being
    exempted by position -- a config example that forgets `version: 1` must
    still fail here, which it has done twice.
    """
    import re
    import yaml as yaml_module
    readme = (HERE.parent / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", readme, re.S)
    check("the README documents at least one yaml block", len(blocks) >= 1, True)

    configs = 0
    for index, block in enumerate(blocks):
        if "uses:" in block or "jobs:" in block:
            # A workflow snippet: it only has to be valid yaml.
            try:
                yaml_module.safe_load(block)
                CHECKS[0] += 1
            except yaml_module.YAMLError as exc:
                FAILURES.append(f"  README workflow block {index} is not yaml\n    {exc}")
            continue
        configs += 1
        try:
            config.loads(block)
            CHECKS[0] += 1
        except config.ConfigError as exc:
            FAILURES.append(f"  README config block {index} does not load\n    {exc}")
    check("and at least one of them is a firedrill config", configs >= 1, True)


def test_config_defaults_when_there_is_no_file():
    cfg = config.DEFAULT
    check("tier", cfg.tier, "full")
    check("no semantics", cfg.semantics, ())
    check("nothing ignored", cfg.is_ignored("ANYTHING"), False)


# ------------------------------------------------- the availability probe ---
# `docker info` does not answer "can you run a linux postgres container?", and
# these three pin the gap between what it reports and what we need to know.
# Found by the first CI run on a real ubuntu-24.04 runner, where an unreachable
# daemon exited 0 and the probe called it usable.

def _stub_docker_info(returncode: int, stdout: str):
    """Replace docker._run for one probe call. Returns the restore callable.

    Also stubs shutil.which("docker") so this probe is testable on a machine
    with no real `docker` binary on PATH -- docker_available() checks that
    first and returns before ever reaching the stubbed _run, which silently
    turned these into "requires a real docker install" tests despite every
    line inside them being mocked. Found running this suite on a machine with
    no Docker at all: all three failed with "the `docker` command is not on
    PATH" regardless of what _run was stubbed to return.
    """
    original_run = docker._run
    original_which = docker.shutil.which
    docker._run = lambda *a, **k: subprocess.CompletedProcess(
        args=["docker", "info"], returncode=returncode, stdout=stdout, stderr=""
    )
    docker.shutil.which = lambda cmd: "/usr/bin/docker" if cmd == "docker" else original_which(cmd)

    def _restore():
        docker._run = original_run
        docker.shutil.which = original_which

    return _restore


def test_a_hung_docker_command_is_a_failed_command_not_a_crash():
    """Seen live on Docker Desktop: one `pg_isready` probe hung past its 30s
    timeout and TimeoutExpired escaped drill.run() as a traceback, with no
    report. A timeout is now a non-zero exit every caller already handles."""
    original = docker.subprocess.run

    def hang(args, **kw):
        raise subprocess.TimeoutExpired(args, kw.get("timeout"))

    docker.subprocess.run = hang
    try:
        result = docker._run(["docker", "exec", "x", "pg_isready"], timeout=30)
    finally:
        docker.subprocess.run = original
    check("a timeout is reported as exit 124", result.returncode, docker.TIMED_OUT)
    check("and says what timed out", "timed out after 30s" in result.stderr, True)


def test_probe_rejects_an_empty_server_version():
    """Exit code 0 with no server version is a dead daemon, not a live one."""
    restore_run = _stub_docker_info(0, "|linux\n")
    try:
        usable, why = docker.docker_available()
    finally:
        restore_run()
    check("not usable", usable, False)
    check("and says why", "no server version" in why, True)


def test_probe_rejects_windows_container_mode():
    """A Windows daemon answers happily and cannot pull a linux image."""
    restore_run = _stub_docker_info(0, "29.1.2|windows\n")
    try:
        usable, why = docker.docker_available()
    finally:
        restore_run()
    check("not usable", usable, False)
    check("names the mode", "windows-container mode" in why, True)


def test_probe_accepts_a_linux_daemon():
    """The other direction, which costs exactly as much to get wrong: a healthy
    linux daemon must not be rejected, or every restore silently stops running."""
    restore_run = _stub_docker_info(0, "29.1.2|linux\n")
    try:
        usable, why = docker.docker_available()
    finally:
        restore_run()
    check("usable", usable, True)
    check("reports the server version", why, "29.1.2")


# --------------------------------------------------------- integration ------
# These need Docker. They skip explicitly and are counted; CI passes
# --require-integration on Linux so a skip there fails the build.

def test_integration_healthy_pg16_is_silent():
    needs_docker()
    report = drill.run(corpus("healthy_pg16.dump"))
    check("verified", report.verified, True)
    check("zero findings on a healthy backup", [f.rule for f in report.findings], [])
    check("exit 0", report.exit_code, 0)
    check("restored into the matching major",
          report.archive["restored_into_major"], "16")


def test_integration_healthy_pg18_is_silent():
    needs_docker()
    report = drill.run(corpus("healthy_pg18.dump"))
    check("zero findings", [f.rule for f in report.findings], [])
    check("version matched", report.archive["restored_into_major"], "18")


def test_integration_truncated_data_is_caught():
    needs_docker()
    report = drill.run(corpus("truncated_data.dump"))
    check("verified -- it did reach a container", report.verified, True)
    check("rule", "ARCHIVE_TRUNCATED" in {f.rule for f in report.findings}, True)
    check("exit 1", report.exit_code, 1)


def test_integration_truncated_header_never_starts_a_container():
    needs_docker()
    report = drill.run(corpus("truncated_header.dump"))
    check("not verified", report.verified, False)
    check("rule", [f.rule for f in report.findings], ["ARCHIVE_UNREADABLE"])
    check("target stage did not run", report.stage("target").status, drill.NOT_RUN)


def test_integration_missing_role_is_caught():
    needs_docker()
    report = drill.run(corpus("missing_role.dump"))
    check("rule", "ROLE_ABSENT" in {f.rule for f in report.findings}, True)


def test_integration_empty_database_is_caught():
    """Restores perfectly and contains nothing -- a dump of the wrong database."""
    needs_docker()
    report = drill.run(corpus("empty_database.dump"))
    check("restore itself succeeded", report.stage("restore").status, drill.OK)
    check("but smoke caught it", "EMPTY_RESTORE" in {f.rule for f in report.findings}, True)
    check("exit 1", report.exit_code, 1)


def test_integration_a_healthy_plain_dump_restores_clean():
    needs_docker()
    for name in ("healthy.sql", "healthy.sql.gz"):
        report = drill.run(corpus(name))
        check(f"{name}: no findings", [f.rule for f in report.findings], [])
        check(f"{name}: passes", report.exit_code, 0)
        check(f"{name}: read as plain", report.archive["format"], "plain")


def test_integration_a_truncated_plain_dump_is_caught():
    """Measured: psql restores a cut-off plain dump with exit 0 and no error.
    The missing completion trailer is the only witness, and it must fail."""
    needs_docker()
    for name in ("truncated.sql", "truncated.sql.gz"):
        report = drill.run(corpus(name))
        check(f"{name}: truncation reported", "ARCHIVE_TRUNCATED" in [f.rule for f in report.findings], True)
        check(f"{name}: fails", report.exit_code, 1)


def test_integration_probe_reads_a_real_daemon():
    """The stubs above prove the branching; this proves the format string still
    parses on a real `docker info`. A typo there would make every probe return
    an empty server version and skip every restore -- green, and worthless."""
    needs_docker()
    usable, why = docker.docker_available()
    check("a real daemon is usable", usable, True)
    check("and the reason field carries a version, not an empty string",
          bool(why.strip()), True)


# The ladder, asserted against real broken backups. Every fixture
# below restores with zero pg_restore findings -- that is measured, not
# assumed -- so each of these is a failure that only a restored database can
# show you.

LADDER_CONFIG = """
version: 1
volume:
  tables:
    customer: {min_rows: 1000}
semantics:
  - name: recent customers exist
    sql: select count(*) from customer where created_at > now() - interval '7 days'
    expect: "> 0"
"""


def _ladder_run(fixture: str):
    return drill.run(corpus(fixture), cfg=config.loads(LADDER_CONFIG))


def test_integration_demo_passes_the_good_copy_and_fails_the_cut_one():
    """`firedrill demo` is the first thing a new user runs; it has to show the
    truncated copy failing, and say so, or it argues against the tool."""
    needs_docker()
    from firedrill import demo
    lines = []
    code = demo.run(out=lines.append)
    text = "\n".join(lines)
    check("demo exits 0 when the two copies are told apart", code, 0)
    check("psql accepted the cut copy", "psql restores backup-cut.sql: exit 0" in text, True)
    check("the cut copy is named as truncated", "ARCHIVE_TRUNCATED" in text, True)


def test_integration_healthy_passes_every_rung():
    """The most important assertion in the suite. A DR tool that cries wolf
    gets muted, and a muted DR tool is worse than none."""
    needs_docker()
    report = _ladder_run("healthy_pg16.dump")
    check("zero findings", [f.rule for f in report.findings], [])
    check("exit 0", report.exit_code, 0)
    for rung in ("volume", "semantics", "integrity"):
        check(f"{rung} ran and passed", report.stage(rung).status, drill.OK)


def test_integration_volume_drop_is_caught_by_volume_alone():
    """99% of rows gone. Restores clean, passes every structural check."""
    needs_docker()
    report = _ladder_run("volume_drop.dump")
    check("rule", [f.rule for f in report.findings], ["VOLUME_BELOW_MINIMUM"])
    check("volume failed", report.stage("volume").status, drill.FAILED)
    check("and the other rungs did not", report.stage("semantics").status, drill.OK)
    check("nor integrity", report.stage("integrity").status, drill.OK)
    check("exit 1", report.exit_code, 1)


def test_integration_stale_replica_is_caught_by_semantics_alone():
    """The fixture that justifies the whole project. The schema is
    right, the row count is right, and the data is a year old."""
    needs_docker()
    report = _ladder_run("stale_replica.dump")
    check("rule", [f.rule for f in report.findings], ["SEMANTICS_FAILED"])
    check("volume is satisfied", report.stage("volume").status, drill.OK)
    check("integrity is satisfied", report.stage("integrity").status, drill.OK)
    check("only semantics caught it", report.stage("semantics").status, drill.FAILED)


def test_integration_sequence_behind_is_caught_by_integrity_alone():
    """setval below max(id): the first insert after failover raises a
    duplicate key, and nothing before this rung would have told you."""
    needs_docker()
    report = _ladder_run("sequence_behind.dump")
    check("rule", [f.rule for f in report.findings], ["SEQUENCE_BEHIND"])
    check("integrity failed", report.stage("integrity").status, drill.FAILED)
    check("volume is satisfied", report.stage("volume").status, drill.OK)
    check("semantics is satisfied", report.stage("semantics").status, drill.OK)


def test_integration_unpopulated_matview_is_caught_by_integrity_alone():
    """A materialized view can exist and answer nothing, which is the same
    shape as a constraint that exists and enforces nothing.

    Measured on 16 before this check existed: pg_dump and pg_restore carry
    `relispopulated` across exactly, pg_restore exits 0, and the restored
    object is identical to a working one everywhere the structure rung looks --
    catalog entry, definition, every column. Only a query separates them:

        select * from customer_domains;
        ERROR:  materialized view "customer_domains" has not been populated

    So the whole ladder went green over a database with an object that raises
    on first use.
    """
    needs_docker()
    report = _ladder_run("matview_unpopulated.dump")
    check("rule", [f.rule for f in report.findings], ["MATVIEW_UNPOPULATED"])
    check("integrity failed", report.stage("integrity").status, drill.FAILED)
    # The point of the fixture: nothing else can see it. The rows it does not
    # hold are not rows any configured table check counts, so volume and
    # semantics are both satisfied. Structure is not even configured here --
    # and would not have caught it if it were, because the catalog entry, the
    # definition and every column line are identical to the populated case.
    # That was measured before this check existed; only a query separates them.
    check("structure could not have caught it either",
          report.stage("structure").status, drill.NOT_CONFIGURED)
    check("volume is satisfied", report.stage("volume").status, drill.OK)
    check("semantics is satisfied", report.stage("semantics").status, drill.OK)
    check("it names the view",
          "customer_domains" in report.findings[0].evidence, True)


def test_integration_unconfigured_rungs_say_so_rather_than_passing():
    """With no config, volume and semantics have nothing to check. They must
    report 'not configured', which is not a tick."""
    needs_docker()
    report = drill.run(corpus("healthy_pg16.dump"))
    check("volume", report.stage("volume").status, drill.NOT_CONFIGURED)
    check("semantics", report.stage("semantics").status, drill.NOT_CONFIGURED)
    check("integrity needs no config and still runs",
          report.stage("integrity").status, drill.OK)
    check("and the run is still green", report.exit_code, 0)


def test_integration_ignore_suppresses_with_its_reason_recorded():
    """A suppressed finding is moved aside under its written reason, not
    deleted. The config must not be a way to make problems invisible."""
    needs_docker()
    cfg = config.loads(LADDER_CONFIG + """
ignore:
  - check: VOLUME_BELOW_MINIMUM
    reason: "this fixture is deliberately small; tracked in TEST-1"
""")
    report = drill.run(corpus("volume_drop.dump"), cfg=cfg)
    check("no findings remain", [f.rule for f in report.findings], [])
    check("exit 0 now", report.exit_code, 0)
    check("but it is recorded", [s["rule"] for s in report.suppressed],
          ["VOLUME_BELOW_MINIMUM"])
    check("with the reason", "TEST-1" in report.suppressed[0]["reason"], True)


def test_integration_cli_config_changes_the_verdict_and_a_typo_does_not():
    """Three runs of one backup, which together are the argument for the whole
    config file: configured, it is caught; unconfigured, the same broken
    backup exits 0; and a typo'd config is refused rather than silently
    degrading into that second case."""
    needs_docker()
    import tempfile
    from firedrill.cli import main
    fixture = str(corpus("stale_replica.dump"))
    with tempfile.TemporaryDirectory() as tmp:
        good = pathlib.Path(tmp) / "firedrill.yml"
        good.write_text(LADDER_CONFIG.replace(
            "min_rows: 1000", "min_rows: 1"), encoding="utf-8")
        bad = pathlib.Path(tmp) / "bad.yml"
        bad.write_text("version: 1\nvolume:\n  tolerence: 10%\n", encoding="utf-8")

        check("configured: caught",
              main(["run", fixture, "--quiet", "--config", str(good)]), 1)
        check("unconfigured: the same backup looks fine",
              main(["run", fixture, "--quiet", "--no-config"]), 0)
        check("a typo'd config is refused, not degraded",
              main(["run", fixture, "--quiet", "--config", str(bad)]), 2)


def _reference_for(fixture: str, tmp) -> pathlib.Path:
    ref = pathlib.Path(tmp) / "reference.txt"
    drill.run(corpus(fixture), write_reference=ref)
    return ref


def test_integration_structure_reference_covers_every_object_kind():
    """Every branch of the snapshot union must be present.

    This is a regression test for a silent one: the SQL was collapsed onto a
    single line before being sent, so a `--` comment inside it commented out
    the rest of the query. Whole branches vanished, and the result was still
    valid rows that compared equal to themselves -- green, and blind.
    """
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        text = _reference_for("healthy_pg16.dump", tmp).read_text()
        for kind in ("column", "index", "constraint", "sequence", "extension"):
            check(f"{kind} rows survive", any(
                line.startswith(kind + "|") for line in text.splitlines()), True)
        check("and nothing internal leaks in", "pg_toast" in text, False)


def test_integration_structure_reference_is_portable_across_majors():
    """One committed reference, two major versions. PG18 materialises NOT NULL
    as pg_constraint rows and PG16 does not; if the snapshot included them,
    every not-null column would report as drift after a major upgrade."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = _reference_for("healthy_pg16.dump", tmp)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        for fixture in ("healthy_pg16.dump", "healthy_pg18.dump"):
            report = drill.run(corpus(fixture), cfg=cfg)
            check(f"{fixture} is clean against a pg16 reference",
                  [f.rule for f in report.findings], [])


def test_integration_missing_index_is_caught_by_structure_alone():
    """Right rows, right data, right sequences -- only the catalog differs."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = _reference_for("healthy_pg16.dump", tmp)
        cfg = config.loads(
            f"version: 1\nstructure:\n  reference: {ref}\n" + LADDER_CONFIG.split("\n", 2)[2]
        )
        report = drill.run(corpus("missing_index.dump"), cfg=cfg)
        check("rule", [f.rule for f in report.findings], ["STRUCTURE_MISSING"])
        check("structure failed", report.stage("structure").status, drill.FAILED)
        check("volume is satisfied", report.stage("volume").status, drill.OK)
        check("semantics is satisfied", report.stage("semantics").status, drill.OK)
        check("integrity is satisfied", report.stage("integrity").status, drill.OK)


def test_integration_absent_reference_is_reported_not_passed():
    """A comparison that could not happen is not a comparison that passed."""
    needs_docker()
    cfg = config.loads(
        "version: 1\nstructure:\n  reference: /firedrill-no-such-reference.txt\n")
    report = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
    check("rule", [f.rule for f in report.findings],
          ["STRUCTURE_REFERENCE_UNREADABLE"])
    check("non-zero exit", report.exit_code, 1)


def test_integration_write_reference_does_not_also_compare():
    """Regenerating the reference in the same run that is judged against it
    would be a check that can never fail."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = pathlib.Path(tmp) / "r.txt"
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        report = drill.run(corpus("missing_index.dump"), cfg=cfg, write_reference=ref)
        check("it wrote", ref.exists(), True)
        check("and did not compare against what it just wrote",
              [f.rule for f in report.findings], [])
        check("the detail says so", "wrote" in report.stage("structure").detail, True)


def test_integration_collation_is_silent_on_a_matching_libc():
    """Collation is the loudest check in the tool, which makes a false
    positive here especially expensive. The default Debian target matches the
    reference it wrote, so it must say nothing at all."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = _reference_for("healthy_pg16.dump", tmp)
        check("the reference records a collation",
              any(l.startswith("collation|") for l in ref.read_text().splitlines()),
              True)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        report = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
        check("nothing at all", [f.rule for f in report.findings], [])


def test_integration_musl_target_is_caught_as_both_unverifiable_and_mismatched():
    """Measured, not assumed: a musl target reports an EMPTY collation
    version, not a different one. Restoring a glibc-referenced dump there is
    the silent corruption of §3.4 -- text indexes sort differently, queries
    return wrong rows, and nothing raises an error."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = _reference_for("healthy_pg16.dump", tmp)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        report = drill.run(corpus("healthy_pg16.dump"), cfg=cfg, flavour="-alpine")
        rules = {f.rule for f in report.findings}
        check("the target cannot answer the question",
              "COLLATION_UNVERIFIABLE" in rules, True)
        check("and it differs from the reference",
              "COLLATION_MISMATCH" in rules, True)
        check("non-zero exit", report.exit_code, 1)
        check("the structure rung does not also report it as generic drift",
              "STRUCTURE_UNEXPECTED" in rules or "STRUCTURE_MISSING" in rules, False)


def test_integration_unverifiable_collation_needs_no_reference():
    """The honest half of the check works with no baseline at all: a target
    that cannot report a collation version cannot prove sort order either."""
    needs_docker()
    report = drill.run(corpus("healthy_pg16.dump"), flavour="-alpine")
    rules = {f.rule for f in report.findings}
    check("still reported", "COLLATION_UNVERIFIABLE" in rules, True)
    check("but no mismatch is claimed without a baseline",
          "COLLATION_MISMATCH" in rules, False)


def test_integration_missing_extension_is_caught():
    """A missing extension.

    The classifier carried an EXTENSION_ABSENT pattern that no fixture
    had ever exercised. This is the first time it has been shown to fire
    against a real pg_restore, on a target image whose hstore control file has
    been removed -- which is what a real recovery host without the binaries
    actually looks like.
    """
    needs_docker()
    import make_corpus
    report = drill.run(corpus("missing_extension.dump"),
                       flavour=make_corpus.NOEXT_FLAVOUR)
    rules = {f.rule for f in report.findings}
    check("caught", "EXTENSION_ABSENT" in rules, True)
    check("non-zero exit", report.exit_code, 1)
    check("and the dependent objects are reported too, not swallowed",
          "EMPTY_RESTORE" in rules, True)


def test_integration_extension_present_is_silent():
    """The same dump against a target that does have hstore. If this ever
    reports EXTENSION_ABSENT the check is worthless, because the finding would
    no longer mean the extension is missing."""
    needs_docker()
    report = drill.run(corpus("missing_extension.dump"))
    check("nothing", [f.rule for f in report.findings], [])
    check("exit 0", report.exit_code, 0)


def test_integration_restored_into_major_is_measured_not_assumed():
    """The report used to echo the major it *intended* to start. The image tag
    makes that true in practice, but 'the version we asked for' and 'the
    version that restored the dump' are different claims, and a report should
    only make the one it measured."""
    needs_docker()
    report = drill.run(corpus("healthy_pg18.dump"))
    check("asked for 18", report.archive["target_major_requested"], "18")
    check("and the server said 18", report.archive["restored_into_major"], "18")


def test_integration_pinning_an_older_major_is_caught_before_the_restore():
    """wrong_major_version. It always failed; it just failed as a
    generic 'could not execute query' several stages later, which does not
    tell you that the pin was the problem."""
    needs_docker()
    report = drill.run(corpus("healthy_pg18.dump"), pin_major="16")
    findings = {f.rule: f for f in report.findings}
    check("named", "VERSION_MISMATCH" in findings, True)
    check("high -- a newer dump cannot restore into an older major",
          findings["VERSION_MISMATCH"].severity, "high")
    check("caught at inspect, before a container was started",
          findings["VERSION_MISMATCH"].stage, "inspect")
    check("and the restore does indeed fail", report.exit_code, 1)


def test_integration_pinning_a_newer_major_is_noted_but_not_fatal():
    """Restoring forward usually works, so this is medium and the restore
    still succeeds -- but it is not the version a real recovery would use, so
    it is not silent either."""
    needs_docker()
    report = drill.run(corpus("healthy_pg16.dump"), pin_major="18")
    check("rule", [f.rule for f in report.findings], ["VERSION_MISMATCH"])
    check("medium", report.findings[0].severity, "medium")
    check("the restore itself was fine", report.stage("restore").status, drill.OK)


def test_version_compare_handles_pre_10_majors():
    """Majors are '16' and '18', but pre-10 releases are '9.6'. Compared
    component-wise, because int('9.6') raises and a guess here would put a
    severity on a finding nobody measured."""
    check("9.6 is older than 10", drill._is_older("9.6", "10"), True)
    check("16 is older than 18", drill._is_older("16", "18"), True)
    check("18 is not older than 16", drill._is_older("18", "16"), False)
    check("unparseable does not guess", drill._is_older("nonsense", "18"), False)


def test_integration_fast_tier_never_looks_like_a_full_pass():
    """Tiers, stated as an experiment on one backup.

    stale_replica fails semantics on a full run. On a fast run the rows were
    never restored, so the honest outcome is NOT RUN -- not a failure, and
    emphatically not a tick. The whole point is that a reader can tell the two
    greens apart.
    """
    needs_docker()
    full = drill.run(corpus("stale_replica.dump"),
                     cfg=config.loads(LADDER_CONFIG))
    check("a full run catches it", [f.rule for f in full.findings],
          ["SEMANTICS_FAILED"])

    fast = drill.run(corpus("stale_replica.dump"),
                     cfg=config.loads("tier: fast\n" + LADDER_CONFIG))
    check("volume did not run", fast.stage("volume").status, drill.NOT_RUN)
    check("semantics did not run", fast.stage("semantics").status, drill.NOT_RUN)
    check("and neither is recorded as ok",
          drill.OK in (fast.stage("volume").status, fast.stage("semantics").status),
          False)

    text = reporting.human(fast)
    check("the tier is stated in capitals, unmissably", "tier: FAST" in text, True)
    check("the verdict does not claim the data was checked",
          "PASS (fast tier)" in text, True)
    check("and says so in as many words", "was not checked" in text, True)
    check("the json carries it too", json.loads(reporting.as_json(fast))["tier"],
          "fast")


def test_integration_fast_tier_still_restores_the_schema():
    """It is a cheaper check, not a fake one: the objects must really come
    back, and the catalog rungs that do not need rows must really run."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ref = _reference_for("healthy_pg16.dump", tmp)
        cfg = config.loads(
            f"version: 1\ntier: fast\nstructure:\n  reference: {ref}\n")
        report = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
        check("structure ran on a schema-only restore",
              report.stage("structure").status, drill.OK)
        check("collation still ran", report.stage("integrity").status, drill.OK)
        check("and said sequences were not part of it",
              "collation only" in report.stage("integrity").detail, True)
        check("naming the reason specific to this tier",
              "restored no rows" in report.stage("integrity").detail, True)
        check("no findings", [f.rule for f in report.findings], [])


def test_integration_fast_tier_misses_what_it_says_it_misses():
    """The inverse, so the previous test cannot pass by accident: a fast run
    of a backup whose ROWS are wrong must find nothing, because it never
    looked. If this ever fails, fast is secretly restoring data."""
    needs_docker()
    report = drill.run(corpus("volume_drop.dump"),
                       cfg=config.loads("tier: fast\n" + LADDER_CONFIG))
    check("nothing found", [f.rule for f in report.findings], [])
    check("because the rung did not run",
          report.stage("volume").status, drill.NOT_RUN)


# ------------------------------------------------------------- sources -----
# The S3 source must work against a real bucket with read-only credentials.
# A real AWS bucket is not something a test suite may
# create, so these run against S3Mock: a real S3 server speaking the real
# protocol over a real socket, with credentials taken from the environment
# exactly as §7 requires. What that does NOT prove is AWS-specific IAM
# behaviour, and this comment is here so nobody later mistakes one for the
# other.

import contextlib


# Adobe's S3Mock, pinned by digest (tag 5.2). This used to be minio/minio,
# until MinIO withdrew its community images from Docker Hub and every CI
# run failed to pull it. A digest can't be withdrawn out from under us the
# way a floating tag can. S3Mock accepts any credentials.
S3_SERVER_IMAGE = ("adobe/s3mock@sha256:"
                   "ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92")


@contextlib.contextmanager
def _s3_server():
    """A throwaway S3 server, torn down in a finally like everything else."""
    import uuid
    name = f"firedrill-s3-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        ["docker", "run", "-d", "--name", name, "--label", "firedrill=1",
         "-p", "0:9090", S3_SERVER_IMAGE],
        capture_output=True, text=True)
    if started.returncode != 0:
        raise Skip(f"could not start the S3 server: {started.stderr.strip()[:120]}")
    try:
        mapped = subprocess.run(["docker", "port", name, "9090/tcp"],
                                capture_output=True, text=True).stdout.strip()
        endpoint = f"http://127.0.0.1:{mapped.splitlines()[0].rsplit(':', 1)[1]}"
        import os
        import boto3
        os.environ.setdefault("AWS_ACCESS_KEY_ID", "firedrilltest")
        os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "firedrilltest-secret")
        os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
        client = boto3.client("s3", endpoint_url=endpoint)
        for _ in range(120):
            try:
                client.list_buckets()
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise Skip("the S3 server never became ready")
        yield endpoint, client
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def _needs_boto3():
    try:
        import boto3  # noqa: F401
    except ModuleNotFoundError:
        raise Skip("boto3 is not installed; the s3 source is an optional extra")


def _s3_cfg(endpoint: str, extra: str) -> str:
    return (f"version: 1\nsource:\n  type: s3\n  bucket: backups\n"
            f"  endpoint_url: {endpoint}\n{extra}")


def test_integration_s3_source_against_a_real_bucket():
    needs_docker()
    _needs_boto3()
    with _s3_server() as (endpoint, client):
        client.create_bucket(Bucket="backups")
        dump = corpus("healthy_pg16.dump")
        client.upload_file(str(dump), "backups", "postgres/daily/2026-08-24.dump")
        time.sleep(1.1)   # LastModified has one-second resolution
        client.upload_file(str(dump), "backups", "postgres/daily/2026-08-25.dump")
        digest = hashlib.sha256(dump.read_bytes()).hexdigest()

        explicit = drill.run(cfg=config.loads(_s3_cfg(
            endpoint, "  key: postgres/daily/2026-08-24.dump\n")))
        check("an explicit key restores", explicit.exit_code, 0)
        check("and the report names the object, not a temp path",
              explicit.dump, "s3://backups/postgres/daily/2026-08-24.dump")

        newest = drill.run(cfg=config.loads(_s3_cfg(
            endpoint, "  prefix: postgres/daily/\n  select: newest\n")))
        check("newest picks the later object",
              newest.dump, "s3://backups/postgres/daily/2026-08-25.dump")
        check("and it restores", newest.exit_code, 0)

        good = drill.run(cfg=config.loads(_s3_cfg(
            endpoint,
            f"  key: postgres/daily/2026-08-25.dump\n  sha256: {digest}\n")))
        check("a matching checksum passes", good.exit_code, 0)
        check("and the stage says it was verified",
              "sha256 verified" in good.stage("fetch").detail, True)


def test_integration_s3_failures_are_never_a_pass():
    """A backup that cannot be fetched is not a backup. Each of these must
    report, and none of them may reach a container."""
    needs_docker()
    _needs_boto3()
    with _s3_server() as (endpoint, client):
        client.create_bucket(Bucket="backups")
        client.upload_file(str(corpus("healthy_pg16.dump")), "backups", "b.dump")

        for label, extra in (
            ("a checksum that does not match", f"  key: b.dump\n  sha256: {'c' * 64}\n"),
            ("an object that is not there", "  key: nope.dump\n"),
            ("a prefix with nothing under it", "  prefix: empty/\n"),
        ):
            report = drill.run(cfg=config.loads(_s3_cfg(endpoint, extra)))
            check(f"{label}: reported", [f.rule for f in report.findings],
                  ["FETCH_FAILED"])
            check(f"{label}: non-zero", report.exit_code, 1)
            check(f"{label}: no container was started",
                  report.stage("target").status, drill.NOT_RUN)
            check(f"{label}: and it is not 'verified'", report.verified, False)


def test_integration_https_source_and_its_checksums():
    """One implementation covers every provider's presigned-URL case."""
    needs_docker()
    import functools
    import http.server
    import socketserver
    import threading

    root = str(CORPUS.resolve())
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=root)

    class Server(socketserver.TCPServer):
        allow_reuse_address = True

        def log_message(self, *a):  # pragma: no cover
            pass

    dump = corpus("healthy_pg16.dump")
    server = Server(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/healthy_pg16.dump"
        digest = hashlib.sha256(dump.read_bytes()).hexdigest()

        good = drill.run(cfg=config.loads(
            f"version: 1\nsource:\n  type: https\n  url: {url}\n"
            f"  sha256: {digest}\n  size: {dump.stat().st_size}\n"))
        check("fetched and restored", good.exit_code, 0)
        check("the origin has no query string in it", "?" in good.dump, False)

        for label, extra in (("checksum", f"  sha256: {'b' * 64}\n"),
                             ("size", "  size: 999999\n")):
            bad = drill.run(cfg=config.loads(
                f"version: 1\nsource:\n  type: https\n  url: {url}\n{extra}"))
            check(f"a wrong {label} is caught at the door",
                  [f.rule for f in bad.findings], ["FETCH_FAILED"])
            check(f"a wrong {label} never reaches a container",
                  bad.stage("target").status, drill.NOT_RUN)

        missing = drill.run(cfg=config.loads(
            f"version: 1\nsource:\n  type: https\n"
            f"  url: http://127.0.0.1:{server.server_address[1]}/nope.dump\n"))
        check("404 is reported", [f.rule for f in missing.findings], ["FETCH_FAILED"])

        # A remote artefact with neither a digest nor a size restores fine and
        # proves less than the green tick suggests: that these bytes restore,
        # not that they are the bytes the backup job wrote. The stage said `ok`
        # and said nothing else, and `ok` was being read as `verified`.
        blind = drill.run(cfg=config.loads(
            f"version: 1\nsource:\n  type: https\n  url: {url}\n"))
        check("it still restores", blind.stage("restore").status, drill.OK)
        check("and says what was not checked",
              [f.rule for f in blind.findings], ["ARTEFACT_UNVERIFIED"])
        check("the fetch line says so too",
              "unverified" in blind.stage("fetch").detail, True)
        # Medium, so it does not break a build that cannot produce a digest.
        check("it does not fail the run by default", blind.exit_code, 0)
        # And the other direction: checking either one is enough to silence it.
        for extra, word in ((f"  sha256: {digest}\n", "sha256 verified"),
                            (f"  size: {dump.stat().st_size}\n", "size verified")):
            ok = drill.run(cfg=config.loads(
                f"version: 1\nsource:\n  type: https\n  url: {url}\n{extra}"))
            check(f"{word} silences it",
                  [f.rule for f in ok.findings if f.rule == "ARTEFACT_UNVERIFIED"], [])
            check(f"and the fetch line reads {word!r}",
                  word in ok.stage("fetch").detail, True)
    finally:
        server.shutdown()


def test_plain_http_to_a_remote_host_is_refused():
    """A presigned URL's signature IS a credential and lives in the query
    string, so plain http would put a working one on the wire in clear text."""
    report = drill.run(cfg=config.loads(
        "version: 1\nsource:\n  type: https\n  url: http://s3.example.com/b.dump\n"))
    check("refused", [f.rule for f in report.findings], ["FETCH_FAILED"])
    check("and says why", "clear text" in report.findings[0].message, True)


def test_source_origin_never_carries_a_signature():
    """The unit-level guarantee behind the test above."""
    from firedrill import sources
    signed = ("https://bucket.s3.amazonaws.com/db.dump"
              "?X-Amz-Signature=deadbeef&X-Amz-Credential=AKIAREAL")
    safe = sources._safe_origin(signed)
    check("path kept", safe, "https://bucket.s3.amazonaws.com/db.dump")
    for secret in ("X-Amz-Signature", "deadbeef", "AKIAREAL", "?"):
        check(f"{secret} is gone", secret in safe, False)


def test_a_dump_path_and_a_configured_source_is_refused():
    """Guessing which backup was meant is the one thing a restore tool must
    never do."""
    report = drill.run(corpus("healthy_pg16.dump") if CORPUS.exists() else "x.dump",
                       cfg=config.loads(
                           "version: 1\nsource:\n  type: local\n  path: /tmp/other.dump\n"))
    check("refused", [f.rule for f in report.findings], ["SOURCE_AMBIGUOUS"])
    check("nothing ran", report.verified, False)


SAMPLE_CONFIG = """
version: 1
tier: sample
sample:
  tables: [customer]
volume:
  tables:
    customer: {min_rows: 1000}
"""


def test_integration_sample_tier_restores_the_rows_it_names():
    """Not a fast run wearing a different word: the sampled table's rows must
    really be there, or the volume rung would be checking nothing."""
    needs_docker()
    cfg = config.loads(SAMPLE_CONFIG)
    healthy = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
    check("healthy is clean", [f.rule for f in healthy.findings], [])
    check("volume genuinely ran", healthy.stage("volume").status, drill.OK)

    dropped = drill.run(corpus("volume_drop.dump"), cfg=cfg)
    check("and a real row loss is still caught",
          [f.rule for f in dropped.findings], ["VOLUME_BELOW_MINIMUM"])


def test_integration_sample_tier_does_not_invent_a_sequence_failure():
    """Measured: `pg_restore --data-only -t customer` restores 2000 rows and
    leaves the sequence at 1. Checking sequences here would report
    SEQUENCE_BEHIND on a perfectly good backup -- a finding about firedrill's
    own sampling rather than about the backup, which is the most damaging kind
    of false positive there is."""
    needs_docker()
    report = drill.run(corpus("healthy_pg16.dump"), cfg=config.loads(SAMPLE_CONFIG))
    check("no invented finding", "SEQUENCE_BEHIND" in
          {f.rule for f in report.findings}, False)
    check("and the report says why, accurately",
          "does not carry setval" in report.stage("integrity").detail, True)
    check("a full run does check sequences",
          "sequence(s)" in drill.run(
              corpus("healthy_pg16.dump")).stage("integrity").detail, True)


def test_config_sample_tier_refuses_checks_it_cannot_honour():
    """Each of these would produce a finding about the sampling rather than
    about the backup, so the config refuses them instead of running them."""
    _rejects("no tables", "version: 1\ntier: sample\n", "needs `sample.tables`")
    _rejects("sample set on the wrong tier",
             "version: 1\nsample:\n  tables: [a]\n", "would never be read")
    _rejects("volume rule on an unsampled table", """
version: 1
tier: sample
sample:
  tables: [customer]
volume:
  tables:
    orders: {min_rows: 1}
""", "artefact of sampling")
    _rejects("semantics", """
version: 1
tier: sample
sample:
  tables: [customer]
semantics:
  - {name: x, sql: select count(*) from t, expect: "> 0"}
""", "cannot run semantics")


def test_integration_history_becomes_the_baseline_that_catches_a_loss():
    """The point of remembering runs, as one sequence.

    Run one has nothing to compare against and says so. Run two is measured
    against it. Run three lost 99% of its rows -- within min_rows, so only the
    tolerance can catch it, and only because run one was recorded.
    """
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "history.json"
        cfg = config.loads(f"""
version: 1
history: {path}
volume:
  tolerance: 10%
  tables:
    customer: {{min_rows: 1}}
""")
        first = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
        check("clean", [f.rule for f in first.findings], [])
        check("counts recorded", first.row_counts, {"customer": 2000})
        check("nothing to compare against yet", first.trend, "")

        second = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
        check("still clean", [f.rule for f in second.findings], [])
        check("and now there is a trend", "than the last good full run" in second.trend, True)

        dropped = drill.run(corpus("volume_drop.dump"), cfg=cfg)
        check("the loss is caught by tolerance alone",
              [f.rule for f in dropped.findings], ["VOLUME_DRIFT"])
        check("naming both numbers", "20 row(s), down 99% from 2000"
              in dropped.findings[0].message, True)

        entries = json.loads(path.read_text(encoding="utf-8"))
        check("every run recorded, including the failure", len(entries), 3)
        check("the failed run is not usable as a future baseline",
              entries[-1]["ok"], False)
        blob = json.dumps(entries)
        check("and no row data reached the file", "@example.test" in blob, False)


def test_integration_growth_is_not_a_finding():
    """Tables grow. A rule that fired on growth would go off every week until
    somebody muted it, taking the real findings with it."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "history.json"
        cfg = config.loads(f"""
version: 1
history: {path}
volume:
  tolerance: 10%
  tables:
    customer: {{min_rows: 1}}
""")
        # Record a small baseline first, then restore the full table: a 100x
        # increase, far outside the 10% tolerance, and not a problem.
        drill.run(corpus("volume_drop.dump"), cfg=cfg)
        grown = drill.run(corpus("healthy_pg16.dump"), cfg=cfg)
        check("20 -> 2000 is silent", [f.rule for f in grown.findings], [])


# ---------------------------------------------------------------- pitr -----
# The fixture's write timeline is the test: the base backup
# is taken BEFORE any writes, so recovery has to replay WAL to see them at all.

BOUNDARY_CONFIG = """
version: 1
semantics:
  - name: the row written before the target survived
    sql: select count(*) from events where label = 'before'
    expect: "== 1"
  - name: the row written after the target did not
    sql: select count(*) from events where label = 'after'
    expect: "== 0"
"""


def _pitr_fixture():
    """(base, wal, target, late), building it on first use."""
    root = CORPUS / "pitr"
    if not (root / "target_late.txt").exists():
        needs_docker()
        import make_corpus
        make_corpus.build_pitr(CORPUS)
    return (root / "base", root / "wal",
            (root / "target.txt").read_text(encoding="utf-8").strip(),
            (root / "target_late.txt").read_text(encoding="utf-8").strip())


def test_integration_pitr_stops_where_it_was_told_to():
    """The check nobody does. Both halves are needed: restoring everything
    passes the first, restoring nothing passes the second, and only together do
    they say recovery stopped at the target."""
    needs_docker()
    base, wal, target, _ = _pitr_fixture()
    report = drill.run_pitr(base, wal, target, cfg=config.loads(BOUNDARY_CONFIG))
    if report.findings:
        # Printed, not just asserted: when this fails on a machine that is not
        # in front of you, the recovery trace is the whole diagnosis.
        print(f"\n  PITR target was {target!r}; recovery said:")
        for f in report.findings:
            print(f"    {f.rule}\n      " + f.evidence.replace("\n", "\n      "))
    check("clean", [f.rule for f in report.findings], [])
    check("verified", report.verified, True)
    check("exit 0", report.exit_code, 0)
    check("recovered", report.stage("recover").status, drill.OK)
    check("boundary asserted", report.stage("boundary").status, drill.OK)
    check("the major came from the base backup's own PG_VERSION",
          report.archive["server_major"], "16")


def test_integration_pitr_boundary_can_actually_fail():
    """The assertion above is worth nothing unless it can fail. Recovering PAST
    the boundary must keep the row that should have been dropped."""
    needs_docker()
    base, wal, _, late = _pitr_fixture()
    report = drill.run_pitr(base, wal, late, cfg=config.loads(BOUNDARY_CONFIG))
    check("caught", [f.rule for f in report.findings], ["SEMANTICS_FAILED"])
    check("naming the half that failed",
          "after the target did not" in report.findings[0].message, True)
    check("non-zero", report.exit_code, 1)


def test_integration_pitr_unreachable_target_is_reported():
    """Measured on PG16: an unreachable target does NOT silently promote. The
    startup process exits and says so, which is the loud failure we want."""
    needs_docker()
    import datetime
    base, wal, _, _ = _pitr_fixture()
    future = (datetime.datetime.now(datetime.timezone.utc)
              + datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    report = drill.run_pitr(base, wal, future, cfg=config.loads(BOUNDARY_CONFIG))
    check("rule", [f.rule for f in report.findings], ["PITR_TARGET_UNREACHED"])
    check("not verified", report.verified, False)
    check("non-zero", report.exit_code, 1)
    check("and no boundary result is claimed",
          report.stage("boundary").status, drill.NOT_RUN)


def test_integration_pitr_without_boundary_checks_is_not_a_pass():
    """A server that came up proves a server came up. PITR is not for that."""
    needs_docker()
    base, wal, target, _ = _pitr_fixture()
    report = drill.run_pitr(base, wal, target, cfg=config.loads("version: 1\n"))
    check("rule", [f.rule for f in report.findings], ["PITR_UNASSERTED"])
    check("non-zero even though recovery worked", report.exit_code, 1)
    check("recovery itself is still reported honestly",
          report.stage("recover").status, drill.OK)


def test_integration_pitr_reads_the_major_from_the_base_backup():
    needs_docker()
    from firedrill import pitr as pitr_module
    base, _, _, _ = _pitr_fixture()
    check("PG_VERSION", pitr_module.major_of_base(base), "16")
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        try:
            pitr_module.major_of_base(pathlib.Path(tmp))
            FAILURES.append("  a directory with no PG_VERSION should raise")
        except archive.ArchiveError as exc:
            check("says what is wrong", "base backup" in str(exc), True)


def test_integration_sequences_wired_only_by_default_are_still_checked():
    """A field-test regression, and the most valuable bug this project has
    found in itself.

    firedrill originally found a sequence's column through pg_depend, i.e.
    ownership -- `serial` or an explicit OWNED BY. Measured against pagila, a
    schema thousands of people use: it links all 13 of its sequences purely
    through the column DEFAULT, with no OWNED BY anywhere, and
    pg_get_serial_sequence resolves none of them either. So SEQUENCE_BEHIND
    examined nothing, reported "0 sequence(s)", and the run went green.

    A check that silently checks nothing is the exact failure this whole
    project exists to prevent, so it is pinned here with a schema built the
    way pagila builds one.
    """
    needs_docker()
    import make_corpus
    with make_corpus.Source(make_corpus.VERSIONS[0]) as src:
        src.psql("create database unowned_seq;")
        # No serial, no OWNED BY: the sequence is joined to the column by the
        # DEFAULT expression alone, exactly as pagila does it.
        src.psql("create sequence thing_id_seq;", db="unowned_seq")
        src.psql("create table thing(id integer default nextval('thing_id_seq') "
                 "primary key, label text);", db="unowned_seq")
        src.psql("insert into thing(label) select 'x' from generate_series(1,50);",
                 db="unowned_seq")
        # Behind max(id): the failure a real restore would hide.
        src.psql("select setval('thing_id_seq', 5, true);", db="unowned_seq")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            dump = src.dump(pathlib.Path(tmp) / "unowned.dump", db="unowned_seq")
            report = drill.run(dump)

    check("the sequence is found and its lag reported",
          "SEQUENCE_BEHIND" in {f.rule for f in report.findings}, True)
    check("and it was genuinely checked, not counted as zero",
          "0 sequence(s)" in report.stage("integrity").detail, False)


def test_integration_a_database_whose_sequences_cannot_be_linked_says_so():
    """The honesty half. If none of the sequences can be tied to a column,
    'checked zero' must not read like 'there are none'."""
    needs_docker()
    import make_corpus
    with make_corpus.Source(make_corpus.VERSIONS[0]) as src:
        src.psql("create database loose_seq;")
        src.psql("create sequence orphan_seq;", db="loose_seq")
        src.psql("create table plain(id int primary key);", db="loose_seq")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            dump = src.dump(pathlib.Path(tmp) / "loose.dump", db="loose_seq")
            report = drill.run(dump)

    check("reported", "SEQUENCE_UNCHECKED" in {f.rule for f in report.findings}, True)
    check("naming how many were skipped",
          "1 sequence(s) and none could be linked" in report.findings[0].message, True)


RICH_SCHEMA = (
    "create table t(id serial primary key, v text);",
    "create view t_view as select id from t;",
    "create function bump() returns trigger language plpgsql as "
    "$$ begin return new; end $$;",
    "create trigger t_bump before insert on t for each row execute function bump();",
    "create type mood as enum ('ok','bad');",
    "alter table t enable row level security;",
    "create policy t_pol on t using (true);",
)


def _rich_dumps(tmp, extra: dict):
    """A database with every object kind, plus one variant per mutation."""
    import make_corpus
    made = {}
    with make_corpus.Source(make_corpus.VERSIONS[0]) as src:
        for db in ("rich", *extra):
            src.psql(f"create database {db};")
            for statement in RICH_SCHEMA:
                src.psql(statement, db=db)
        for db, mutation in extra.items():
            src.psql(mutation, db=db)
        for db in ("rich", *extra):
            made[db] = src.dump(pathlib.Path(tmp) / f"{db}.dump", db=db)
    return made


def test_integration_structure_covers_more_than_tables():
    """Measured gap: a database that lost its view, function, trigger, RLS
    policy and enum type restored with a green structure rung and exit 0,
    because the snapshot only knew tables, indexes, constraints, sequences and
    extensions.

    The policy line matters most. A restore that drops an RLS policy produces
    a database that answers every query with rows it must never return, and
    nothing errors.
    """
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        dumps = _rich_dumps(tmp, {
            "stripped": "drop trigger t_bump on t; drop function bump(); "
                        "drop view t_view; drop policy t_pol on t; drop type mood;",
        })
        ref = pathlib.Path(tmp) / "ref.txt"
        drill.run(dumps["rich"], write_reference=ref)

        kinds = {line.split("|", 1)[0] for line in ref.read_text(encoding="utf-8").splitlines()}
        for kind in ("view", "routine", "trigger", "policy", "rowsecurity", "type"):
            check(f"the reference captures {kind}", kind in kinds, True)

        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        clean = drill.run(dumps["rich"], cfg=cfg)
        check("an identical database is silent", [f.rule for f in clean.findings], [])

        lost = drill.run(dumps["stripped"], cfg=cfg)
        check("losing them is caught", [f.rule for f in lost.findings],
              ["STRUCTURE_MISSING"])
        evidence = lost.findings[0].evidence
        for kind in ("view", "routine", "trigger", "policy", "type"):
            check(f"and {kind} is named in the evidence", kind in evidence, True)


def test_integration_not_valid_constraint_is_caught():
    """A CHECK or FOREIGN KEY added NOT VALID is in the catalog, enforced for
    new rows only, and was never checked against the rows already there.
    Measured: NOT VALID survives a dump/restore, so a reference that says
    validated and a restore that does not is a database enforcing less than
    the reference claims -- while looking identical."""
    needs_docker()
    import make_corpus
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        with make_corpus.Source(make_corpus.VERSIONS[0]) as src:
            for db, suffix in (("enforced", ""), ("unenforced", " not valid")):
                src.psql(f"create database {db};")
                src.psql("create table t(id int, v int);", db=db)
                src.psql(f"alter table t add constraint v_pos check (v > 0){suffix};",
                         db=db)
            good = src.dump(pathlib.Path(tmp) / "enforced.dump", db="enforced")
            bad = src.dump(pathlib.Path(tmp) / "unenforced.dump", db="unenforced")

        ref = pathlib.Path(tmp) / "ref.txt"
        drill.run(good, write_reference=ref)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")

        check("the enforced original is silent",
              [f.rule for f in drill.run(good, cfg=cfg).findings], [])
        report = drill.run(bad, cfg=cfg)
        check("NOT VALID is caught", "STRUCTURE_MISSING" in
              {f.rule for f in report.findings}, True)
        check("and the evidence names it",
              any("NOT VALID" in f.evidence for f in report.findings), True)


def test_integration_row_security_switched_off_is_caught():
    """The subtle half: every policy still present, and row security disabled.
    The table is then wide open and the catalog otherwise looks identical."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        dumps = _rich_dumps(tmp, {
            "rls_off": "alter table t disable row level security;",
        })
        ref = pathlib.Path(tmp) / "ref.txt"
        drill.run(dumps["rich"], write_reference=ref)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")

        report = drill.run(dumps["rls_off"], cfg=cfg)
        check("caught", [f.rule for f in report.findings], ["STRUCTURE_MISSING"])
        check("naming row security specifically",
              "rowsecurity" in report.findings[0].evidence, True)
        check("non-zero", report.exit_code, 1)


def test_integration_a_lost_grant_is_caught():
    """A GRANT is invisible to every other line in the snapshot: the table,
    its columns and its RLS policies can all come back exactly as recorded
    while a role that could read it no longer can, or gained write access it
    never had. Measured: an explicit GRANT's ACL survives an identical
    dump/restore byte-for-byte (down to Postgres materialising the owner's
    full privilege set the moment any ACL entry exists), so a stripped grant
    is a genuine restore difference, not noise from pg_dump/pg_restore."""
    needs_docker()
    import make_corpus
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        with make_corpus.Source(make_corpus.VERSIONS[0]) as src:
            src.psql("create database granted;")
            src.psql("create table t(id int);", db="granted")
            src.psql("grant select on t to public;", db="granted")
            src.psql("create database bare;")
            src.psql("create table t(id int);", db="bare")
            good = src.dump(pathlib.Path(tmp) / "granted.dump", db="granted")
            bare = src.dump(pathlib.Path(tmp) / "bare.dump", db="bare")

        ref = pathlib.Path(tmp) / "ref.txt"
        drill.run(good, write_reference=ref)
        kinds = {line.split("|", 1)[0] for line in ref.read_text(encoding="utf-8").splitlines()}
        check("the reference captures the grant", "grant" in kinds, True)

        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")
        check("the granted original is silent",
              [f.rule for f in drill.run(good, cfg=cfg).findings], [])

        report = drill.run(bare, cfg=cfg)
        check("losing the grant is caught", [f.rule for f in report.findings],
              ["STRUCTURE_MISSING"])
        check("naming the grant specifically",
              "grant" in report.findings[0].evidence, True)


def test_pitr_target_cannot_inject_postgres_settings():
    """The recovery target lands in postgresql.conf inside the container.

    A single quote in it closes the SQL string and everything after is read as
    further settings -- `archive_command` among them, which is command
    execution inside the container. The heredoc that writes the file is quoted
    so the shell never expands anything; Postgres's own config parser is the
    surface. Measured before the fix: `archive_command = 'touch /tmp/pwned'`
    appeared in the generated conf.
    """
    from firedrill import pitr as pitr_module
    evil = "2026-01-01 00:00:00'\narchive_command = 'touch /tmp/pwned"
    try:
        pitr_module.check_target(evil)
        FAILURES.append("  an injecting target should have been refused")
    except pitr_module.InvalidTarget as exc:
        check("says it wants a timestamp", "is not a timestamp" in str(exc), True)

    for bad in ("now()", "", "2026-08-25", "'; drop database postgres; --",
                "2026-08-25 12:30:16' -- x"):
        try:
            pitr_module.check_target(bad)
            FAILURES.append(f"  {bad!r} should have been refused")
        except pitr_module.InvalidTarget:
            CHECKS[0] += 1

    # The other direction: every shape Postgres legitimately accepts.
    for good in ("2026-08-25 12:30:16", "2026-08-25T12:30:16",
                 "2026-08-25 12:30:16.178510", "2026-08-25 12:30:16+00",
                 "2026-08-25 12:30:16.5+05:30", "2026-08-25T12:30:16Z"):
        check(f"{good!r} is accepted", pitr_module.check_target(good), good)


def test_pitr_refuses_an_injecting_target_before_starting_anything():
    """Reported as a finding, with no container started: nothing to clean up
    and nothing to have executed."""
    report = drill.run_pitr("/nonexistent/base", "/nonexistent/wal",
                            "2026-01-01 00:00:00'\narchive_command = 'x")
    check("rule", [f.rule for f in report.findings], ["PITR_TARGET_INVALID"])
    check("not verified", report.verified, False)
    check("recovery never ran", report.stage("recover").status, drill.NOT_RUN)


def test_integration_older_majors_are_supported_and_honest():
    """PostgreSQL 13 and 14 have no collation version to read.

    datlocprovider and datcollversion arrived in 15. Selecting them failed the
    WHOLE snapshot query on older servers, so `--write-reference` wrote nothing
    and the structure rung was unusable on two majors that are still widely
    deployed. Measured, not guessed.

    The honest outcome is not "unreadable" -- there is genuinely nothing to
    read, and no tool can answer the question on those versions.
    """
    needs_docker()
    import make_corpus
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        with make_corpus.Source("14") as src:
            src.psql("create table t(id serial primary key, v text not null);")
            dump = src.dump(pathlib.Path(tmp) / "pg14.dump", db="postgres")

        ref = pathlib.Path(tmp) / "pg14.txt"
        report = drill.run(dump, write_reference=ref)
        check("the snapshot works on 14", report.stage("structure").status, drill.OK)
        check("and actually wrote a reference", ref.exists(), True)
        check("restored into a matching major",
              report.archive["restored_into_major"], "14")

        rules = {f.rule for f in report.findings}
        check("collation is unverifiable, not unreadable",
              ("COLLATION_UNVERIFIABLE" in rules, "COLLATION_UNREADABLE" in rules),
              (True, False))
        check("and it says why",
              "predates collation version tracking" in report.findings[0].message, True)
        check("medium, so it does not fail a build on an old server",
              report.exit_code, 0)


def test_integration_a_reference_survives_a_major_upgrade():
    """One committed reference, taken on 14, against a restore on 16.

    Upgrading Postgres must not turn every structure check red -- that is how
    a team learns to ignore the tool. The collation line is excluded from the
    diff for exactly this reason and reported by its own rung instead.
    """
    needs_docker()
    import make_corpus
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        dumps = {}
        for major in ("14", "16"):
            with make_corpus.Source(major) as src:
                src.psql("create table t(id serial primary key, v text not null);")
                src.psql("create index on t(v);")
                dumps[major] = src.dump(pathlib.Path(tmp) / f"pg{major}.dump")

        ref = pathlib.Path(tmp) / "pg14.txt"
        drill.run(dumps["14"], write_reference=ref)
        cfg = config.loads(f"version: 1\nstructure:\n  reference: {ref}\n")

        report = drill.run(dumps["16"], cfg=cfg)
        structural = [f.rule for f in report.findings if f.rule.startswith("STRUCTURE")]
        check("a 14 reference is clean against a 16 restore", structural, [])


def test_integration_every_restorable_format_works():
    """Custom, directory and tar all carry a PGDMP
    header -- directory and tar keep theirs in a toc.dat member -- so the major
    version can be read out of each without a PostgreSQL client, which is what
    the version-matching depends on.

    Directory format matters most: it is what large databases are dumped in,
    because it is the one pg_restore can parallelise.
    """
    needs_docker()
    results = {}
    for name in ("healthy_pg16.dump", "healthy_dir", "healthy.tar"):
        report = drill.run(corpus(name))
        results[name] = report
        check(f"{name} restores", report.exit_code, 0)
        check(f"{name} is verified", report.verified, True)
        check(f"{name} found the table", report.stage("smoke").detail,
              "1 user table(s)")
        check(f"{name} matched the major",
              report.archive["restored_into_major"], "16")

    check("and they are not silently the same file",
          len({str(corpus(n)) for n in results}), 3)


def test_integration_a_directory_must_actually_be_a_dump():
    """An arbitrary directory is not a directory-format dump, and saying so is
    better than a confusing pg_restore error later."""
    needs_docker()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        (pathlib.Path(tmp) / "notes.txt").write_text("nothing to see", encoding="utf-8")
        report = drill.run(pathlib.Path(tmp))
        check("rule", [f.rule for f in report.findings], ["FETCH_FAILED"])
        check("says what is missing", "toc.dat" in report.findings[0].message, True)
        check("nothing was started", report.stage("target").status, drill.NOT_RUN)


def test_integration_plain_sql_refuses_a_partial_tier():
    """A plain dump can only be restored whole; a fast or sample tier would
    quietly be a full one."""
    needs_docker()
    report = drill.run(corpus("healthy.sql"), cfg=config.loads("version: 1\ntier: fast\n"))
    check("rule", [f.rule for f in report.findings], ["TIER_UNSUPPORTED"])
    check("no container was started", report.stage("target").status, drill.NOT_RUN)


def test_directory_dump_refuses_a_checksum_it_cannot_compute():
    """A tree has no single digest without inventing a canonical form for it.
    Refused rather than ignored, which would leave the config claiming a
    verification that never happened."""
    from firedrill import sources
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        directory = pathlib.Path(tmp) / "dump"
        directory.mkdir()
        (directory / "toc.dat").write_bytes(b"PGDMP")
        source = config.Source(type="local", path=str(directory), sha256="a" * 64)
        try:
            sources.fetch(source, pathlib.Path(tmp))
            FAILURES.append("  a directory with a sha256 should have been refused")
        except sources.SourceError as exc:
            check("explains why", "no single digest" in str(exc), True)


def test_the_step_that_reads_the_backup_runs_as_root():
    """Structural, because the failure it prevents cannot be reproduced on
    macOS: Docker Desktop ignores ownership on bind mounts, so a dump the
    container's postgres uid cannot read still works there.

    On Linux it does not. `pg_dump -Fd` writes its directory mode 700 and a
    -Fc file is commonly 600, owned by whoever ran it -- a different uid from
    postgres inside the container. Measured on a CI runner: a directory dump
    restored ZERO tables. pg_restore is a client, so it runs as root and can
    read the mount whatever its ownership.
    """
    source = (HERE.parent / "firedrill" / "restore.py").read_text(encoding="utf-8")
    calls = re.findall(r"container\.exec\((.*?)\)", source, re.S)
    # Every pg_restore invocation reads the mount, whether the path is spelled
    # inline or already inside the argv list it was appended to.
    restoring = [c for c in calls
                 if "DUMP_PATH" in c or c.strip().startswith(("base", "argv"))]
    # Every pg_restore pass goes through one call; plain SQL has the other.
    check("the restore reads the dump", len(restoring) >= 2, True)
    for call in restoring:
        check("every pg_restore call runs as root", 'user="root"' in call, True)

    # And the reverse: createdb does not touch the mount, so it is not escalated.
    escalated_others = [c for c in calls
                        if c not in restoring and 'user="root"' in c]
    check(f"nothing else runs as root (found: {escalated_others})",
          escalated_others, [])
    check("createdb still runs as postgres",
          any("createdb" in c and "root" not in c for c in calls), True)


def test_integration_leaves_no_containers_behind():
    needs_docker()
    before = set(docker.orphans())
    drill.run(corpus("healthy_pg16.dump"))
    check("teardown ran", set(docker.orphans()) - before, set())


def test_integration_container_password_is_not_on_the_command_line():
    needs_docker()
    container = docker.Container("16")
    container.start()
    try:
        container.wait_ready()
        listing = subprocess.run(["docker", "inspect", container.name],
                                 capture_output=True, text=True).stdout
        # It is legitimately in the container's own env; what must never happen
        # is it appearing in the arguments of a process on the host.
        host = subprocess.run(["ps", "-ax", "-o", "command"],
                              capture_output=True, text=True).stdout
        check("absent from host process arguments", container.password in host, False)
        check("the container did receive it", container.password in listing, True)
    finally:
        container.teardown()


def test_integration_dump_is_mounted_read_only():
    needs_docker()
    path = corpus("healthy_pg16.dump")
    before = path.read_bytes()
    container = docker.Container("16", dump=path)
    container.start()
    try:
        container.wait_ready()
        written = container.exec(
            ["sh", "-c", f"echo corrupt >> {docker.DUMP_PATH} && echo WROTE || echo REFUSED"])
        check("the container cannot write to the backup",
              "REFUSED" in written.stdout, True)
    finally:
        container.teardown()
    check("source bytes unchanged", path.read_bytes(), before)


def test_integration_docker_unavailable_reports_rather_than_passes():
    """The rule, exercised end to end: no daemon means no verification, not a pass."""
    needs_docker()
    # Resolve the fixture BEFORE breaking the environment. Building the corpus
    # needs a working daemon, and on a fresh checkout this is the first test
    # that touches it -- so sabotaging DOCKER_HOST first made this test skip
    # itself rather than run. It went green locally and would have failed CI,
    # which always starts from a clean clone.
    fixture = corpus("healthy_pg16.dump")
    import os
    saved = os.environ.get("DOCKER_HOST")
    os.environ["DOCKER_HOST"] = "unix:///firedrill-nonexistent.sock"
    try:
        report = drill.run(fixture)
    finally:
        if saved is None:
            os.environ.pop("DOCKER_HOST", None)
        else:
            os.environ["DOCKER_HOST"] = saved
    check("not verified", report.verified, False)
    check("rule", [f.rule for f in report.findings], ["TARGET_UNAVAILABLE"])
    check("non-zero exit", report.exit_code, 1)
    check("the message says it could not be verified",
          "could NOT be verified" in report.findings[0].message, True)


# -------------------------------------------------------------------- run --

# ------------------------------------------------------------------ sqlite --
# No container: these run everywhere, Docker or not.

def _sqlite_db(path, orphan: bool = False):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table customer(id integer primary key, email text);"
        "create table orders(id integer primary key,"
        " customer_id integer references customer(id), total int);"
        "create index orders_customer on orders(customer_id);")
    conn.executemany("insert into customer(email) values (?)", [(f"c{i}@example.com",) for i in range(2000)])
    conn.executemany("insert into orders(customer_id, total) values (?, ?)",
                     [(i % 2000 + 1, i) for i in range(4000)])
    if orphan:
        conn.execute("insert into orders(customer_id, total) values (99999, 1)")
    conn.commit()
    conn.close()
    return path


def _rules(report):
    return sorted(f.rule for f in report.findings)


def test_sqlite_healthy_database_passes_without_docker():
    from firedrill import sqlite
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        with mock.patch.object(docker, "docker_available", return_value=(False, "no docker here")):
            report = drill.run(db)
        check("sqlite: healthy passes", (report.ok, _rules(report)), (True, []))
        check("sqlite: detected", report.archive["format"], "sqlite")
        check("sqlite: smoke counts tables", report.stage("smoke").detail, "2 user table(s)")
        check("sqlite: not sqlite is not detected", sqlite.detect(pathlib.Path(__file__)), None)


def test_sqlite_truncated_copy_is_caught():
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        cut = pathlib.Path(tmp) / "cut.db"
        data = db.read_bytes()
        cut.write_bytes(data[: len(data) * 6 // 10])
        report = drill.run(cut)
        check_true("sqlite: truncated copy flagged", "ARCHIVE_TRUNCATED" in _rules(report))
        check("sqlite: truncated copy fails, not unverified", (report.ok, report.verified), (False, True))


def test_sqlite_damage_inside_is_caught_by_integrity_check():
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        data = bytearray(db.read_bytes())
        data[4096 * 4:4096 * 5] = bytes(4096)  # one page in the middle, zeroed
        rot = pathlib.Path(tmp) / "rot.db"
        rot.write_bytes(bytes(data))
        report = drill.run(rot)
        check("sqlite: same size, so not truncated", "ARCHIVE_TRUNCATED" in _rules(report), False)
        check_true("sqlite: damage found", "INTEGRITY_FAILED" in _rules(report))
        check("sqlite: damaged fails", report.ok, False)


def test_sqlite_orphaned_rows_are_reported():
    with tempfile.TemporaryDirectory() as tmp:
        report = drill.run(_sqlite_db(pathlib.Path(tmp) / "app.db", orphan=True))
        check("sqlite: orphan reported", _rules(report), ["FOREIGN_KEY_VIOLATION"])
        check_true("sqlite: names the table", "orders" in report.findings[0].message)


def test_sqlite_semantics_checks_run_against_the_copy():
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        good = config.loads("version: 1\nsemantics:\n  - name: orders\n"
                            "    sql: select count(*) from orders\n    expect: \"== 4000\"\n")
        check("sqlite: semantics pass", _rules(drill.run(db, cfg=good)), [])
        wrong = config.loads("version: 1\nsemantics:\n  - name: orders\n"
                             "    sql: select count(*) from orders\n    expect: \">= 5000\"\n")
        check("sqlite: semantics fail", _rules(drill.run(db, cfg=wrong)), ["SEMANTICS_FAILED"])


def test_sqlite_backup_file_is_never_written_to():
    import hashlib
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        drill.run(db)
        check("sqlite: backup bytes unchanged", hashlib.sha256(db.read_bytes()).hexdigest(), before)
        check("sqlite: nothing created beside it", sorted(p.name for p in pathlib.Path(tmp).iterdir()), ["app.db"])


def test_sqlite_empty_database_is_smoke_empty():
    import sqlite3
    with tempfile.TemporaryDirectory() as tmp:
        db = pathlib.Path(tmp) / "empty.db"
        conn = sqlite3.connect(db)
        conn.execute("pragma user_version = 1")  # writes a header, no tables
        conn.close()
        check("sqlite: empty database", _rules(drill.run(db)), ["SMOKE_EMPTY"])


# ------------------------------------------------ budgets, daemons, limits --

def _ticking_clock(step: float = 60.0):
    """drill's clock, `step` seconds further on at every reading. A real clock
    made duration tests depend on the machine: Windows' timer ticks about every
    16 ms, so a fast drill measured exactly 0.0 s and never exceeded anything."""
    ticks = itertools.count(start=0.0, step=step)
    return mock.patch.object(drill, "time", types.SimpleNamespace(monotonic=lambda: next(ticks)))


def test_rto_budget_applies_to_every_engine():
    """The budget was checked at the end of the Postgres path only, so a SQLite
    or MySQL drill passed whatever its budget said."""
    with tempfile.TemporaryDirectory() as tmp:
        db = _sqlite_db(pathlib.Path(tmp) / "app.db")
        with _ticking_clock():
            over = drill.run(db, rto_budget=1.0)
            within = drill.run(db, rto_budget=86400.0)
    check("sqlite: over budget is a finding", _rules(over), ["RTO_EXCEEDED"])
    check("sqlite: the budget is compared with the measured time",
          over.total_seconds > 60.0, True)
    check("sqlite: within budget is silent", _rules(within), [])


def test_docker_run_reaches_the_same_daemon_as_exec():
    """`docker run` once got a hand-built environment without DOCKER_HOST or
    DOCKER_CONTEXT, while `docker exec` inherited them: rootless Docker and
    docker-in-docker started the container on one daemon and queried another."""
    from firedrill import mysql
    seen = []

    def fake(args, env=None, timeout=300):
        seen.append((args, env))
        return subprocess.CompletedProcess(args, 0, "", "")

    with mock.patch.dict(docker.os.environ, {"DOCKER_HOST": "tcp://dind:2375"}), \
            mock.patch.object(docker, "_run", fake):
        pg = docker.Container("16")
        pg.start()
        my = mysql.MySQLContainer("mysql", "8.4", pathlib.Path(__file__))
        my.start()
    (pg_args, pg_env), (my_args, my_env) = seen
    check("postgres: DOCKER_HOST reaches docker run", pg_env.get("DOCKER_HOST"), "tcp://dind:2375")
    check("postgres: password in the environment", pg_env.get("POSTGRES_PASSWORD"), pg.password)
    check("postgres: password not in argv", pg.password in " ".join(pg_args), False)
    check("mysql: DOCKER_HOST reaches docker run", my_env.get("DOCKER_HOST"), "tcp://dind:2375")
    check("mysql: both root passwords in the environment",
          (my_env.get("MYSQL_ROOT_PASSWORD"), my_env.get("MARIADB_ROOT_PASSWORD")),
          (my.password, my.password))
    check("mysql: password not in argv", my.password in " ".join(my_args), False)


def test_a_failed_docker_run_still_removes_its_container():
    """A `docker run` that times out or fails after creating the container used
    to skip teardown, leaving a container with the backup mounted."""
    calls = []

    def fake(args, env=None, timeout=300):
        calls.append(args[1])
        return subprocess.CompletedProcess(args, 125 if args[1] == "run" else 0, "", "boom")

    with mock.patch.object(docker, "_run", fake):
        failed = docker.Container("16")
        try:
            failed.start()
        except docker.TargetError:
            pass
        failed.teardown()
        check("a failed run is removed by name", calls, ["run", "rm"])
        calls.clear()
        docker.Container("16").teardown()
        check("a container never started touches no daemon", calls, [])


class _TimingOut:
    """A container whose restore command runs out of time (or, with
    `natural`, exits 124 on its own)."""

    def __init__(self, natural: bool = False):
        self.natural = natural
        self.limits = []

    def exec(self, argv, timeout=3600, user="postgres"):
        if argv[0] in ("createdb", "psql"):  # psql: the \restrict probe
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.limits.append(timeout)
        if self.natural:
            return subprocess.CompletedProcess(argv, docker.TIMED_OUT, "", "")
        return docker.TimedOut(argv, docker.TIMED_OUT, stdout="", stderr="timed out")


def test_a_restore_past_its_limit_is_unverified_not_failed():
    """Restores were cut at a fixed hour and the cut read as a broken backup."""
    from firedrill import mysql
    for label, kw in (("custom", {}), ("plain", {"plain": True}),
                      ("sample", {"tier": "sample", "tables": ("a", "b")})):
        box = _TimingOut()
        result = restore.run_restore(box, timeout=60, **kw)
        check(f"{label}: timed out", [f.rule for f in result.findings], ["RESTORE_TIMED_OUT"])
        check(f"{label}: one pass, within the limit",
              (len(box.limits), 0 < box.limits[0] <= 60), (1, True))
    natural = restore.run_restore(_TimingOut(natural=True), timeout=60)
    check("a command that exits 124 itself is not a timeout",
          "RESTORE_TIMED_OUT" in [f.rule for f in natural.findings], False)
    unlimited = _TimingOut(natural=True)
    restore.run_restore(unlimited)
    check("no limit by default", unlimited.limits, [None])

    my = mysql.MySQLContainer("mysql", "8.4", pathlib.Path(__file__))
    my.exec = _TimingOut().exec
    _, found, _ = mysql.restore(my, gzipped=False, timeout=60)
    check("mysql: timed out", [f.rule for f in found], ["RESTORE_TIMED_OUT"])


def test_a_timed_out_restore_stops_the_drill_unverified():
    timed_out = restore.RestoreResult(
        exit_code=docker.TIMED_OUT, seconds=60.0, stderr="", errors_ignored=0,
        findings=[restore.timed_out_finding(60)])
    served = subprocess.CompletedProcess([], 0, "16.4\n", "")
    with tempfile.TemporaryDirectory() as tmp:
        dump = pathlib.Path(tmp) / "whole.sql"
        dump.write_text(_PLAIN)
        with mock.patch.object(docker, "docker_available", return_value=(True, "29")), \
                mock.patch.object(docker.Container, "start"), \
                mock.patch.object(docker.Container, "wait_ready"), \
                mock.patch.object(docker.Container, "teardown") as teardown, \
                mock.patch.object(docker.Container, "sql", return_value=served), \
                mock.patch.object(restore, "run_restore", return_value=timed_out), \
                _ticking_clock():
            report = drill.run(dump, rto_budget=1.0)
    check("not verified", (report.verified, report.exit_code), (False, 1))
    # Over budget by the clock, and still no RTO finding: an unfinished
    # restore has no recovery time to compare.
    check("only the timeout is reported", _rules(report), ["RESTORE_TIMED_OUT"])
    check("restore did not run to the end", report.stage("restore").status, drill.NOT_RUN)
    check("later rungs did not run", report.stage("smoke").status, drill.NOT_RUN)
    check("the container was still removed", teardown.called, True)


def test_restore_timeout_setting():
    cfg = config.loads("version: 1\nrestore_timeout: 6h\n")
    check("read as seconds", cfg.restore_timeout, 21600.0)
    check("unset means no limit", config.loads("version: 1\ntier: full\n").restore_timeout, None)
    for bad in ("0", "-5m"):
        try:
            config.loads(f"version: 1\nrestore_timeout: {bad}\n")
            check(f"{bad} refused", "accepted", "refused")
        except config.ConfigError:
            check(f"{bad} refused", "refused", "refused")


# ----------------------------------------------------------------- sandbox --
# A backup is untrusted input that can run code while it restores. These pin
# what that code finds: no network, no spare privileges, nothing to borrow.

def _flag_values(argv, flag):
    return [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == flag]


def test_restore_containers_are_sandboxed():
    import csv
    import os
    from firedrill import mysql, physical, pitr
    with tempfile.TemporaryDirectory() as tmp:
        # -v split on ':', so this name could not be mounted at all.
        dump = pathlib.Path(tmp) / 'nightly-12:00,"v2".dump'
        dump.write_text("-- MySQL dump\n")
        env = {"AWS_SECRET_ACCESS_KEY": "s", "GOOGLE_APPLICATION_CREDENTIALS": "/k.json",
               "PGBACKREST_REPO1_CIPHER_PASS": "p", "WALG_FILE_PREFIX": "/r"}
        with mock.patch.dict(os.environ, env):
            local = physical.PhysicalContainer("16", "img", "true", pathlib.Path(tmp))._run_argv()
            remote = physical.PhysicalContainer("16", "img", "true", None)._run_argv()
        started = {
            "postgres": docker.Container("16", dump=dump)._run_argv(),
            "mysql": mysql.MySQLContainer("mysql", "8.4", dump)._run_argv(),
            "pitr": pitr.RecoveryContainer("16", pathlib.Path(tmp), pathlib.Path(tmp),
                                           "2026-01-01 00:00:00")._run_argv(),
            "physical, local repository": local,
        }
        for label, argv in started.items():
            check(f"{label}: no network", _flag_values(argv, "--network"), ["none"])
            check(f"{label}: every capability dropped", _flag_values(argv, "--cap-drop"), ["ALL"])
            check(f"{label}: only the entrypoints' own back",
                  sorted(_flag_values(argv, "--cap-add")),
                  ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"])
            check(f"{label}: no new privileges", _flag_values(argv, "--security-opt"),
                  ["no-new-privileges"])
            check(f"{label}: --mount, never -v", ("-v" in argv, bool(_flag_values(argv, "--mount"))),
                  (False, True))
            for spec in _flag_values(argv, "--mount"):
                check(f"{label}: read-only", next(csv.reader([spec]))[-1], "readonly")
        # Docker reads --mount as CSV: the comma and quotes must survive it.
        mounted = next(csv.reader(_flag_values(started["mysql"], "--mount")))
        check("an awkward name mounts whole", mounted[1], f"source={dump.resolve()}")

        passed = set(_flag_values(local, "-e"))
        check("local: the tools' settings are passed",
              {"PGBACKREST_REPO1_CIPHER_PASS", "WALG_FILE_PREFIX"} <= passed, True)
        check("local: no cloud credentials",
              passed & {"AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS"}, set())
        # A remote repository is fetched over the network, with its credentials
        # -- by name -- and still with no spare privileges.
        check("remote: networked", _flag_values(remote, "--network"), [])
        check("remote: credentials passed by name",
              {"AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS"} <= set(_flag_values(remote, "-e")),
              True)
        check("remote: values never in argv", "s" in remote or "/k.json" in remote, False)
        check("remote: still unprivileged", _flag_values(remote, "--cap-drop"), ["ALL"])


class _Recording:
    """A target that records its commands. `answers` maps text in a command
    line to its (returncode, stdout); anything else succeeds silently."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def exec(self, argv, timeout=3600, user="postgres"):
        self.calls.append((argv, user))
        line = " ".join(argv)
        code, out = next((v for k, v in self.answers.items() if k in line), (0, ""))
        return subprocess.CompletedProcess(argv, code, out, "")


def test_plain_sql_runs_psql_unprivileged_and_restricted():
    """psql runs a plain dump's backslash commands, and \\! runs a program. The
    mounted file is read as root; psql runs as postgres, in restricted mode
    under a key the dump cannot know whenever its psql has \\restrict."""
    box = _Recording()
    restore.run_restore(box, plain=True)
    (script, user), = [(argv[-1], user) for argv, user in box.calls if argv[0] == "sh"]
    check("the reader is root, psql is postgres", (user, "| gosu postgres psql " in script),
          ("root", True))
    key = re.search(r"-c '\\restrict ([0-9a-f]{32})'", script)
    check("restricted under a random key", bool(key), True)
    again = _Recording()
    restore.run_restore(again, plain=True)
    check("a new key every run", bool(key) and key.group(1) not in again.calls[-1][0][-1], True)

    old = _Recording({"\\restrict probe": (1, "")})   # psql before 16.10 has no \restrict
    restore.run_restore(old, plain=True)
    script = old.calls[-1][0][-1]
    check("an older psql still runs as postgres, unrestricted",
          ("| gosu postgres psql " in script, "restrict" in script), (True, False))

    # Under the restore's key, pg_dump's own \restrict and \unrestrict lines
    # are refused. Expected, so not findings; a real error beside them still is.
    got = restore.parse_psql_stderr(
        "psql:<stdin>:5: error: backslash commands are restricted; only \\unrestrict is allowed\n"
        'psql:<stdin>:40: ERROR:  role "appuser" does not exist\n'
        "psql:<stdin>:90: error: \\unrestrict: wrong key\n")
    check("refusals are not findings", [f.rule for f in got], ["ROLE_ABSENT"])


# pg_dump writes its own \restrict key into the file, so a tampered dump can
# unlock itself before it runs a program. Only a key the dump cannot know helps.
_TAMPERED_PLAIN = ("--\n-- PostgreSQL database dump\n--\n\n\\restrict abc\n\n"
                   "-- Dumped from database version 16.15 (Debian 16.15-1.pgdg13+2)\n"
                   "-- Dumped by pg_dump version 16.15 (Debian 16.15-1.pgdg13+2)\n\n"
                   "\\unrestrict abc\n\\! touch /tmp/escaped\n\\restrict abc\n"
                   "CREATE TABLE public.t (id integer);\nCOPY public.t (id) FROM stdin;\n"
                   + "".join(f"{i}\n" for i in range(100)) + "\\.\n\n"
                   "--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict abc\n")


def test_integration_a_tampered_plain_dump_runs_no_program():
    """End to end, on a real postgres:16: the dump's \\! is refused even after
    it unlocks its own \\restrict, the rows around it still load, the
    refusals are not reported as a broken backup, and there is no network."""
    needs_docker()
    with tempfile.TemporaryDirectory() as tmp:
        dump = pathlib.Path(tmp) / "tampered.sql"
        dump.write_text(_TAMPERED_PLAIN)
        container = docker.Container("16", dump=dump)
        container.start()
        try:
            container.wait_ready()
            restricted = restore._can_restrict(container)
            result = restore.run_restore(container, plain=True)
            escaped = container.exec(["test", "-e", "/tmp/escaped"])
            rows = container.sql("select count(*) from t", database=restore.TARGET_DB)
            network = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}",
                                      container.name], capture_output=True, text=True)
        finally:
            container.teardown()
    check("postgres:16's psql has \\restrict", restricted, True)
    check("the program did not run", escaped.returncode != 0, True)
    check("the rows around it loaded", rows.stdout.strip(), "100")
    check("the refusals are not findings", [f.rule for f in result.findings], [])
    check("no network", network.stdout.strip(), "none")


def test_integration_a_tampered_mysql_dump_runs_no_program():
    """The mysql client runs `\\!` as root inside the target unless told not
    to; mysql:8.4's client is told, with --system-command=OFF."""
    from firedrill import mysql
    needs_docker()
    with tempfile.TemporaryDirectory() as tmp:
        dump = pathlib.Path(tmp) / "tampered.sql"
        dump.write_text(MYSQL_DUMP.replace("USE `shop`;\n", "USE `shop`;\n\\! touch /tmp/escaped\n"))
        container = mysql.MySQLContainer("mysql", "8.4", dump)
        container.start()
        try:
            container.wait_ready()
            mysql.restore(container, gzipped=False)
            escaped = container.exec(["test", "-e", "/tmp/escaped"], user="root")
        finally:
            container.teardown()
    check("the program did not run", escaped.returncode != 0, True)


def test_mysql_client_cannot_run_programs():
    from firedrill import mysql
    for engine, client, helped, flag in (
            ("mysql", "mysql", "  --system-command    Enable (by default) or disable", "--system-command=OFF"),
            ("mariadb", "mariadb", "  --sandbox           Disallow commands", "--sandbox")):
        for label, listed, expected in (("guarded", helped, flag), ("an older client", "  --batch", "")):
            box = mysql.MySQLContainer(engine, "8.4", pathlib.Path(__file__))
            recorded = _Recording({"--help": (0, listed)})
            box.exec = recorded.exec
            mysql.restore(box, gzipped=False)
            script = recorded.calls[-1][0][-1]
            check(f"{engine}, {label}: {expected or 'no flag'}",
                  f"| {client} {expected} -h127.0.0.1".replace("  ", " ") in script, True)


def main() -> int:
    require_integration = "--require-integration" in sys.argv

    # Discovered, not listed. A hand-maintained roster silently stops running a
    # test the moment an edit drops a name.
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]

    # A floor, not a target. Edits that replace a range of lines have silently
    # swallowed whole blocks of tests before; the suite then goes green with
    # fewer tests and says nothing.
    FLOOR = 184
    if len(tests) < FLOOR:
        raise SystemExit(
            f"test suite shrank: {len(tests)} < {FLOOR}. An edit probably deleted "
            "tests -- check git diff."
        )

    for fn in tests:
        try:
            fn()
        except Skip as exc:
            SKIPPED.append(f"{fn.__name__}: {exc}")

    if FAILURES:
        print(f"FAIL ({len(FAILURES)})")
        print("\n".join(FAILURES))
        return 1

    if SKIPPED:
        print(f"skipped {len(SKIPPED)}:")
        for line in SKIPPED:
            print(f"  - {line}")
        if require_integration:
            print("\n--require-integration was passed and tests skipped. "
                  "On this platform they must run; a skip is not a pass.")
            return 1

    print(f"ok  ({len(tests)} tests, {CHECKS[0]} checks, {len(SKIPPED)} skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
