# Changelog

## 0.7.1 - 2026-12-15

- Security: a backup is now treated as untrusted input. Restore containers drop every capability but the five the images' entrypoints use and run with `no-new-privileges`; restores from files (dumps, PITR, local pgBackRest and WAL-G repositories) run with no network and receive no cloud credentials. psql restores plain dumps as `postgres` instead of root, in restricted mode under a per-run key where psql supports it, so a dump's `\!` is refused; the MySQL and MariaDB clients get `--system-command=OFF` / `--sandbox` where supported. Backups are mounted with `--mount`, so a path containing `:` works.
- Security: the GitHub Action passes its inputs to its shell steps as environment variables. They were pasted into the script text, so an input built from untrusted data (a branch name, a PR title) could run commands: `dump: backup-$(...).dump` executed the `$(...)`.
- Fixed: `DOCKER_HOST`, `DOCKER_CONTEXT` and the Docker TLS settings were not passed to `docker run`, which broke rootless Docker and docker-in-docker CI.
- Fixed: a restore longer than one hour was stopped and reported as a broken backup. There is now no limit unless you set `restore_timeout` (or `--restore-timeout`), and a restore that hits it reports `RESTORE_TIMED_OUT` and COULD NOT VERIFY.
- Fixed: `rto_budget` / `--rto` was ignored for MySQL, MariaDB and SQLite backups. It now applies to every engine.
- Fixed: a container whose `docker run` timed out or failed part-way was left behind. It is now removed by name.
- Fixed: on Python 3.10, `firedrill physical walg` crashed reading a WAL-G backup's finish time (`19:34:19.45172Z`), and so did recovery targets with a short fraction or a `+0530` offset. Times are now read the same on every supported Python, and a stop sentinel with no readable finish time is reported as COULD NOT VERIFY.
- Fixed: a MySQL or MariaDB table whose name holds a space (Northwind's `order details`) reached `CHECK TABLE` split in two and was reported as missing.
- Fixed: the Action's `version` input installed nothing: it built `firedrill==X[s3]`, which pip rejects. It now installs `firedrill[s3]==X`.
- The release workflow runs only for version tags, not the moving `v0` tag.
- `--json -` implies `--quiet`, so stdout holds the JSON report and nothing else.
- `firedrill doctor` names the daemon `DOCKER_HOST` points at, warns that a `tcp://` or `ssh://` daemon (docker-in-docker) mounts the backup from its own filesystem, and refuses a malformed value.
- The Docker image's base, `python:3.13-slim`, is pinned by digest.
- CI type-checks the package with mypy and measures branch coverage on the Linux jobs, where every container test runs.

## 0.7.0 - 2026-11-18

- SQLite: `firedrill run app.db` checks a SQLite database with no container: header-exact truncation, smoke, your `semantics:` checks, `integrity_check` and `foreign_key_check`. The backup is copied, never opened in place.

## 0.6.0 - 2026-10-18

- `firedrill demo`: drills a sample backup and a cut-off copy of it, and shows that psql restores the cut copy with exit 0. Needs only Docker.
- `firedrill doctor` prints how to fix each failed check: install or start Docker, switch to Linux containers, socket permissions, scratch space, config.
- Fixed: on Windows (or any non-UTF-8 locale), a single non-ASCII byte in a restore's output made firedrill lose that output entirely. Command output is now always decoded as UTF-8.
- `tests/field_test.py --mysql`: MySQL's sakila and chinook on MySQL 8.4 and MariaDB 11.4, drilled whole and cut two ways.

## 0.5.1 - 2026-10-16

- Documentation: a demo of real output at the top of the README, a security policy, a changelog, and issue templates.

## 0.5.0 - 2026-10-02

- Restore pgBackRest and WAL-G backups with the tool itself (`firedrill physical`).
- Webhook alerts on failure with `--notify`.

## 0.4.0 - 2026-09-27

- Drill a live database with `--live`, keeping the verified dump with `--keep`.
- `s3://` URLs, including the newest object under a prefix.
- Restore into extension images such as pgvector with `--image`.
- Plain-SQL restores now catch errors psql prints without a file prefix.

## 0.3.0 - 2026-09-26

- Plain SQL dumps (`.sql`, `.sql.gz`), with truncated dumps reported as `ARCHIVE_TRUNCATED`.

## 0.2.1 - 2026-09-26

- `firedrill doctor` checks the environment before a run.
- Unpopulated materialized views are reported.
- An unverified fetch is reported as unverified, not ok.
- A hung Docker command fails the run instead of crashing it.

## 0.2.0 - 2026-08-26

- Directory and tar dumps.
- PostgreSQL 13 to 18 tested end to end.
- Structure checks cover views, routines, triggers, RLS policies, types and `NOT VALID` constraints.

## 0.1.1 - 2026-08-25

- GitHub Marketplace action name.

## 0.1.0 - 2026-08-25

- First release: restore a custom-format dump into a version-matched container and report each stage.
