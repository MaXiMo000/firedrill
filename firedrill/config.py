"""firedrill.yml -> typed settings, refusing ambiguity.

This module says "no" a lot, on purpose. Every rejection here is a failure
mode that would otherwise be silent:

* An unknown key is an error, not a warning. A typo'd `tolerence:` that the
  loader ignores means a check the user believes is running is not running,
  and the run goes green. That is the exact shape of failure this whole
  project exists to catch, so it is not tolerated in our own config.
* A key for a feature that is not built is an error naming it. A
  parsed-and-ignored setting is a silent skip wearing a config file's clothes.
* An `ignore:` entry with no written reason is an error. An
  unexplained suppression is how a green run stops meaning anything.
* A `semantics.expect` must be a comparison against a number. The config
  schema structurally cannot express "print this query's result", which is
  how "smoke queries return shapes, never rows" is enforced by
  the parser rather than by reviewer discipline.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re

try:
    import yaml
except ModuleNotFoundError as exc:  # pragma: no cover - import-time guard
    raise ModuleNotFoundError(
        "firedrill needs PyYAML to read a config file. `pip install firedrill` "
        "installs it; `pip install pyyaml` fixes a broken environment."
    ) from exc


class ConfigError(Exception):
    """A config that cannot be honoured exactly as written."""


IMPLEMENTED_TIERS = ("full", "fast", "sample")
ALL_TIERS = ("fast", "sample", "full")

_EXPECT = re.compile(r"^\s*(==|!=|>=|<=|>|<)\s*(-?\d+)\s*$")
_PERCENT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%\s*$")

# A table name is interpolated into a count query, so it is constrained to a
# plain (optionally schema-qualified) identifier here rather than escaped
# later. Refusing the exotic-but-legal cases costs a user with a table called
# "my table" one rename; accepting them costs a quoting bug in a tool that
# runs SQL against a database.
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)?$")

_OPS = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
}


def parse_duration(text: str | int | float) -> float:
    """'45m', '90s', '2h', or bare seconds."""
    if isinstance(text, (int, float)):
        return float(text)
    text = text.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    try:
        if text and text[-1] in units:
            return float(text[:-1]) * units[text[-1]]
        return float(text)
    except ValueError:
        raise ConfigError(
            f"could not read {text!r} as a duration; use 45m, 90s, 2h or a "
            "number of seconds"
        ) from None


def parse_timeout(text: str | int | float, name: str) -> float:
    """A duration that must be positive: a zero limit would stop every run."""
    seconds = parse_duration(text)
    if seconds <= 0:
        raise ConfigError(f"{name} must be a positive duration, got {text!r}")
    return seconds


def parse_percent(text: str) -> float:
    """'10%' -> 0.10. The % is required, because bare 10 is ambiguous."""
    match = _PERCENT.match(str(text))
    if not match:
        raise ConfigError(
            f"tolerance {text!r} must be written as a percentage, e.g. '10%'. "
            "A bare number is ambiguous -- 10 could mean 10% or 10 rows, and "
            "guessing wrong silently changes what passes."
        )
    return float(match.group(1)) / 100.0


def _require_mapping(value, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(mapping: dict, known: tuple[str, ...], where: str) -> None:
    unknown = [k for k in mapping if k not in known]
    if unknown:
        raise ConfigError(
            f"unknown key(s) in {where}: {', '.join(sorted(map(str, unknown)))}. "
            f"Known keys: {', '.join(known)}. This is an error rather than a "
            "warning because an ignored key means a check you think is running "
            "is not."
        )


@dataclasses.dataclass(frozen=True)
class SemanticCheck:
    """A user smoke query and the shape its single value must have."""
    name: str
    sql: str
    op: str
    threshold: int

    def holds(self, value: int) -> bool:
        return _OPS[self.op](value, self.threshold)

    @property
    def expectation(self) -> str:
        return f"{self.op} {self.threshold}"


IMPLEMENTED_SOURCES = ("local", "https", "s3", "live")
# gcs is recognised but refused rather than half-built:
# there is no way to verify it here, and an unverified source is a way to fail
# to fetch a backup while reporting something reassuring.
ALL_SOURCES = ("local", "https", "s3", "live", "gcs")


@dataclasses.dataclass(frozen=True)
class Source:
    """Where the artefact comes from. Read-only by construction (sources.py)."""
    type: str = "local"
    path: str | None = None
    url: str | None = None
    bucket: str | None = None
    key: str | None = None
    prefix: str | None = None
    endpoint_url: str | None = None
    region: str | None = None
    sha256: str | None = None
    size: int | None = None
    url_env: str | None = None     # live: the variable holding the database URL
    keep: str | None = None        # live: a folder to keep the fresh dump in


@dataclasses.dataclass(frozen=True)
class VolumeRule:
    min_rows: int | None = None
    tolerance: float | None = None


@dataclasses.dataclass(frozen=True)
class Config:
    version: int = 1
    tier: str = "full"
    rto_budget: float | None = None
    restore_timeout: float | None = None
    history_path: pathlib.Path | None = None
    structure_reference: pathlib.Path | None = None
    volume_tolerance: float | None = None
    volume_tables: dict = dataclasses.field(default_factory=dict)
    sample_tables: tuple = ()
    jobs: int = 1
    semantics: tuple = ()
    ignore: dict = dataclasses.field(default_factory=dict)
    source: Source | None = None
    path: pathlib.Path | None = None
    image: str | None = None

    def is_ignored(self, rule: str) -> bool:
        return rule in self.ignore

    def reason_for(self, rule: str) -> str:
        return self.ignore.get(rule, "")


DEFAULT = Config()

_TOP = ("version", "source", "target", "tier", "rto_budget", "restore_timeout",
        "history", "structure", "volume", "semantics", "sample", "ignore", "jobs")

_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


def loads(text: str, path: pathlib.Path | None = None) -> Config:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"could not parse the config file: {exc}") from None

    if raw is None:
        raise ConfigError(
            "the config file is empty. Delete it to use defaults, rather than "
            "leaving a file that looks like it configures something."
        )
    raw = _require_mapping(raw, "the config file")
    _reject_unknown(raw, _TOP, "the config file")

    version = raw.get("version")
    if version != 1:
        raise ConfigError(
            f"config version {version!r} is not supported; this build reads "
            "version 1. Set `version: 1` explicitly so an old file cannot be "
            "read under new rules."
        )

    source = _parse_source(raw.get("source"))

    # -- target ------------------------------------------------------------
    target = _require_mapping(raw.get("target"), "target")
    _reject_unknown(target, ("type", "postgres", "image"), "target")
    image = target.get("image")
    if image is not None and "{major}" not in str(image):
        raise ConfigError(
            "target.image needs a {major} slot, e.g. 'pgvector/pgvector:pg{major}'. "
            "A fixed tag would restore every dump into one version, which is "
            "the mismatch this tool exists to avoid.")
    target_type = target.get("type", "docker")
    if target_type != "docker":
        raise ConfigError(
            f"target.type {target_type!r} is not available. Only `docker` "
            "exists: the safest implementation of 'refuses any target it did "
            "not create' is to have no other target."
        )

    # -- tier --------------------------------------------------------------
    tier = raw.get("tier", "full")
    if tier not in ALL_TIERS:
        raise ConfigError(f"tier {tier!r} must be one of {', '.join(ALL_TIERS)}")
    # Every tier in ALL_TIERS is implemented, so there is no "declared but not
    # built" branch left to guard. It is deleted rather than kept as a
    # comforting no-op: an unreachable refusal reads like a live one.

    history = raw.get("history")
    history_path = pathlib.Path(history) if history else None

    # -- jobs ----------------------------------------------------------
    # pg_restore's own --jobs
    # needs no format check here -- an archive it cannot parallelise (a
    # single-table dump, say) just restores serially, no differently from
    # today, so there is no wrong value short of the type itself.
    jobs = raw.get("jobs", 1)
    if not isinstance(jobs, int) or isinstance(jobs, bool) or jobs < 1:
        raise ConfigError(f"jobs must be a positive integer, got {jobs!r}")

    rto = raw.get("rto_budget")
    rto_budget = parse_duration(rto) if rto is not None else None
    limit = raw.get("restore_timeout")
    restore_timeout = parse_timeout(limit, "restore_timeout") if limit is not None else None

    # -- structure ---------------------------------------------------------
    structure = _require_mapping(raw.get("structure"), "structure")
    _reject_unknown(structure, ("reference",), "structure")
    reference = structure.get("reference")
    structure_reference = pathlib.Path(reference) if reference else None

    # -- volume ------------------------------------------------------------
    volume = _require_mapping(raw.get("volume"), "volume")
    _reject_unknown(volume, ("tolerance", "tables"), "volume")
    # A tolerance is a comparison against the last known-good restore, and
    # nothing records one without a history file. Parsing it and
    # then never reading it would be precisely the silently-ignored key that
    # _reject_unknown exists to prevent -- the rule has to bind its author too.
    volume_tolerance = (
        parse_percent(volume["tolerance"]) if "tolerance" in volume else None)

    volume_tables: dict[str, VolumeRule] = {}
    for name, spec in _require_mapping(volume.get("tables"), "volume.tables").items():
        spec = _require_mapping(spec, f"volume.tables.{name}")
        _reject_unknown(spec, ("min_rows", "tolerance"), f"volume.tables.{name}")
        if not _IDENT.match(str(name)):
            raise ConfigError(
                f"volume.tables.{name!r} is not a plain table name. Use `orders` "
                "or `public.orders`; the name goes into a count query, so it is "
                "restricted here rather than escaped later."
            )
        if not spec:
            raise ConfigError(
                f"volume.tables.{name} sets nothing. Give it min_rows or a "
                "tolerance, or remove it -- an empty rule checks nothing while "
                "looking like it checks something."
            )
        min_rows = spec.get("min_rows")
        if min_rows is not None and (not isinstance(min_rows, int) or min_rows < 0):
            raise ConfigError(
                f"volume.tables.{name}.min_rows must be a non-negative integer"
            )
        volume_tables[str(name)] = VolumeRule(
            min_rows=min_rows,
            tolerance=parse_percent(spec["tolerance"]) if "tolerance" in spec
            else None)

    # -- sample ------------------------------------------------------------
    sample = _require_mapping(raw.get("sample"), "sample")
    _reject_unknown(sample, ("tables",), "sample")
    sample_tables = tuple(str(name) for name in (sample.get("tables") or ()))

    if tier == "sample" and not sample_tables:
        raise ConfigError(
            "tier: sample needs `sample.tables`, the tables whose rows should "
            "be restored. Without them it would restore no data at all, which "
            "is `tier: fast` under a name that suggests otherwise."
        )
    if sample and tier != "sample":
        raise ConfigError(
            f"`sample:` is set but tier is {tier!r}, so it would never be read. "
            "A setting that has no effect is the silent skip this loader exists "
            "to prevent."
        )
    for name in sample_tables:
        if not _IDENT.match(name):
            raise ConfigError(
                f"sample.tables entry {name!r} is not a plain table name")

    if tier == "sample":
        unsampled = sorted(set(volume_tables) - set(sample_tables))
        if unsampled:
            raise ConfigError(
                f"volume rules name table(s) whose rows this tier does not "
                f"restore: {', '.join(unsampled)}. They would count zero and "
                "report a loss that is an artefact of sampling, not of the "
                "backup. Add them to sample.tables or drop the rule."
            )

    # -- semantics ---------------------------------------------------------
    semantics = _parse_semantics(raw.get("semantics"))

    if tier == "sample" and semantics:
        raise ConfigError(
            "tier: sample cannot run semantics checks. A smoke query is "
            "arbitrary SQL, so there is no way to know which tables it reads; "
            "against an unsampled table it would return zero and report a "
            "failure that says nothing about the backup. Use tier: full for "
            "semantics, or remove them."
        )

    # -- ignore ------------------------------------------------------------
    ignore = _parse_ignore(raw.get("ignore"))

    return Config(
        version=1,
        source=source, image=image,
        tier=tier,
        rto_budget=rto_budget,
        restore_timeout=restore_timeout,
        history_path=history_path,
        structure_reference=structure_reference,
        volume_tolerance=volume_tolerance,
        volume_tables=volume_tables,
        sample_tables=sample_tables,
        jobs=jobs,
        semantics=tuple(semantics),
        ignore=ignore,
        path=path,
    )


_SOURCE_KEYS = ("type", "path", "url", "bucket", "key", "prefix", "select",
                "endpoint_url", "region", "sha256", "size", "url_env", "keep")

# Which keys make sense for which type. Naming a key the chosen source cannot
# use is an error: it means the user believes they configured something that
# will not be read, which is how the wrong backup gets restored quietly.
_SOURCE_ALLOWED = {
    "local": {"type", "path", "sha256", "size"},
    "https": {"type", "url", "sha256", "size"},
    "s3": {"type", "bucket", "key", "prefix", "select", "endpoint_url",
           "region", "sha256", "size"},
    "live": {"type", "url_env", "keep"},
}


def _parse_source(raw) -> Source | None:
    if raw is None:
        return None
    raw = _require_mapping(raw, "source")
    _reject_unknown(raw, _SOURCE_KEYS, "source")

    kind = raw.get("type", "local")
    if kind not in ALL_SOURCES:
        raise ConfigError(
            f"source.type {kind!r} must be one of {', '.join(ALL_SOURCES)}")
    if kind not in IMPLEMENTED_SOURCES:
        raise ConfigError(
            f"source.type {kind!r} is not implemented yet. Refused rather than "
            "accepted, because a source that cannot fetch is a run that proves "
            "nothing while looking like it tried. For Google Cloud Storage, use "
            "`type: https` with a signed URL today."
        )

    stray = set(raw) - _SOURCE_ALLOWED[kind]
    if stray:
        raise ConfigError(
            f"source type {kind!r} does not use: {', '.join(sorted(stray))}. "
            "Those keys would be silently ignored, and a setting you believe is "
            "in force but is not is how the wrong backup gets restored."
        )

    if kind == "local" and not raw.get("path"):
        raise ConfigError("source.path is required for type: local")
    if kind == "https" and not raw.get("url"):
        raise ConfigError("source.url is required for type: https")
    if kind == "live" and not raw.get("url_env"):
        raise ConfigError(
            "source.url_env is required for type: live -- the NAME of the "
            "environment variable holding the database URL, e.g. DATABASE_URL. "
            "The URL itself never goes in this file.")
    if kind == "s3":
        if not raw.get("bucket"):
            raise ConfigError("source.bucket is required for type: s3")
        if bool(raw.get("key")) == bool(raw.get("prefix")):
            raise ConfigError(
                "source needs exactly one of `key` (an explicit object) or "
                "`prefix` (with the newest object under it chosen). Both, or "
                "neither, is ambiguous about which backup gets restored."
            )
        select = raw.get("select", "newest")
        if select != "newest":
            raise ConfigError(
                f"source.select {select!r} is not supported; only `newest` is. "
                "An explicit object is spelled `key`."
            )

    sha = raw.get("sha256")
    if sha is not None and not _SHA256.match(str(sha)):
        # A digest of only digits is read by YAML as a number, and one with
        # leading zeros loses them entirely -- so the value that arrives here
        # is not the value that was written. Say that, rather than showing the
        # mangled version back and leaving the reader to work it out.
        hint = ("  Quote it: YAML reads a bare all-digit value as a number.\n"
                if not isinstance(sha, str) else "")
        raise ConfigError(
            f"source.sha256 {sha!r} is not a 64-character hex digest.\n"
            f"{hint}"
            "A checksum that cannot be compared is worse than none: it looks "
            "like verification and is not."
        )

    size = raw.get("size")
    if size is not None and (not isinstance(size, int) or size < 0):
        raise ConfigError("source.size must be a non-negative integer of bytes")

    return Source(
        type=kind,
        path=raw.get("path"), url=raw.get("url"),
        bucket=raw.get("bucket"), key=raw.get("key"), prefix=raw.get("prefix"),
        endpoint_url=raw.get("endpoint_url"), region=raw.get("region"),
        sha256=str(sha).lower() if sha is not None else None,
        size=size, url_env=raw.get("url_env"), keep=raw.get("keep"),
    )


def _parse_semantics(raw) -> list[SemanticCheck]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("semantics must be a list of checks")

    checks: list[SemanticCheck] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"semantics[{index}]"
        entry = _require_mapping(entry, where)
        _reject_unknown(entry, ("name", "sql", "expect"), where)

        name = str(entry.get("name") or "").strip()
        if not name:
            raise ConfigError(f"{where} needs a name; it is what the report prints")
        if name in seen:
            raise ConfigError(
                f"two semantics checks are both named {name!r}. Names identify "
                "findings, so duplicates make a report ambiguous."
            )
        seen.add(name)

        sql = str(entry.get("sql") or "").strip().rstrip(";").strip()
        if not sql:
            raise ConfigError(f"{where} ({name}) needs a sql query")
        if ";" in sql:
            raise ConfigError(
                f"{where} ({name}) contains more than one statement. A check is "
                "a single query returning a single number."
            )

        expect = entry.get("expect")
        if expect is None:
            raise ConfigError(
                f"{where} ({name}) needs an `expect` such as '> 0' or '== 0'."
            )
        match = _EXPECT.match(str(expect))
        if not match:
            raise ConfigError(
                f"{where} ({name}) has expect {expect!r}, which is not a "
                "comparison against a number. Write '> 0', '== 0', '>= 100'. "
                "Only comparisons are expressible, because a check whose "
                "result is echoed verbatim could leak data -- the query returns a "
                "count and the config compares it, so no row value can reach a "
                "report."
            )
        checks.append(SemanticCheck(
            name=name, sql=sql, op=match.group(1), threshold=int(match.group(2))
        ))
    return checks


def _parse_ignore(raw) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ConfigError("ignore must be a list of {check, reason} entries")

    ignore: dict[str, str] = {}
    for index, entry in enumerate(raw):
        where = f"ignore[{index}]"
        entry = _require_mapping(entry, where)
        _reject_unknown(entry, ("check", "reason"), where)
        check = str(entry.get("check") or "").strip()
        if not check:
            raise ConfigError(f"{where} needs a `check`, the rule id to suppress")
        reason = str(entry.get("reason") or "").strip()
        if not reason:
            raise ConfigError(
                f"{where} suppresses {check} with no written reason. "
                "Every ignore requires one, and an unexplained suppression is a "
                "config error rather than a warning. It is the one piece of "
                "process this tool imposes, and it is what keeps a green run "
                "meaning something."
            )
        ignore[check] = reason
    return ignore


def load(path: str | pathlib.Path) -> Config:
    path = pathlib.Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from None
    return loads(text, path=path)


def find(start: str | pathlib.Path = ".") -> pathlib.Path | None:
    """firedrill.yml beside the invocation, if there is one."""
    for name in ("firedrill.yml", "firedrill.yaml"):
        candidate = pathlib.Path(start) / name
        if candidate.exists():
            return candidate
    return None
