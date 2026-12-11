"""
Date: August 29, 2026
Summary: Engine-aware parsing and formatting of RDS/Aurora version strings into
    the normalized EngineVersion model. Parsing is dispatched to a per-engine
    parser (a registry keyed by engine family), because each engine's version
    scheme has different segments that determine ordering:
      - postgres / aurora-postgresql / mysql / mariadb: MAJOR.MINOR[.PATCH]
      - aurora-mysql: BASE.mysql_aurora.TRACK (e.g. 8.0.mysql_aurora.3.13.0)
      - db2-*: M.M.MOD.FIX.sbNNNNNNNN.rN (the sb build orders patches)
      - sqlserver-*: M.MM.BUILD.REVISION.vN
      - oracle-*: M.0.0.0.ru-YYYY-MM.(rur-YYYY-MM|spb-N).rN (RU date orders minors;
        at the same RU an SPB ranks above the plain RUR; then revision)
    Each parser fills EngineVersion.sort_key with comparable integer segments so
    max() over same-engine versions yields the genuinely newest one. Fails closed
    (raises UnparseableVersionError) on unrecognized input rather than guessing.
    `major`/`minor` reflect the community/major base for display
    and EOL lookups.
Inputs: engine identifier + version string.
Outputs: EngineVersion; or a formatted string (raw round-trip).
"""

from __future__ import annotations

import re
from typing import Callable, Dict, Tuple

from .models import EngineVersion


class UnparseableVersionError(ValueError):
    """Raised when a version string cannot be parsed for the given engine."""


def _engine_family(engine: str) -> str:
    """Map a specific engine id to its parser family."""
    e = (engine or "").strip().lower()
    if e == "aurora-mysql":
        return "aurora-mysql"
    if e.startswith("db2"):
        return "db2"
    if e.startswith("sqlserver") or e.startswith("custom-sqlserver"):
        return "sqlserver"
    if e.startswith("oracle"):
        return "oracle"
    # MySQL and MariaDB: the MAJOR is the major.minor PAIR (e.g. 5.7, 8.0, 8.4;
    # 10.6, 10.11, 11.4), so 8.0 -> 8.4 is a MAJOR upgrade. These need the
    # major-minor family parser, NOT the plain dotted one (which would collapse
    # 8.0 and 8.4 into major=8).
    if e == "mysql" or e == "mariadb":
        return "mysql-mariadb"
    # postgres, aurora-postgresql (major is the integer), and anything else dotted
    return "dotted"


# --- Per-engine parsers -----------------------------------------------------

# An RDS Extended Support release ends in "-rds.YYYYMMDD" (e.g. 12.22-rds.20250220);
# the date orders those releases, so it is kept as the last sort segment.
_DOTTED_RE = re.compile(r"^(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
                        r"(?:-[Rr][Dd][Ss]\.(?P<rds>\d+))?")
def _rds_release(m: "re.Match[str]") -> int:
    """The Extended Support release date as an int, or 0 if there is none."""
    return int(m.group("rds")) if m.group("rds") else 0


def _parse_dotted(engine: str, ver: str) -> EngineVersion:
    """
    MAJOR.MINOR[.PATCH] — postgres, aurora-postgresql (major is the integer).
    Any text left after the number and the Extended Support release (for
    example "-limitless" in "16.4-limitless") is kept as the variant, so a
    Limitless version is only compared with other Limitless versions.
    """
    m = _DOTTED_RE.match(ver)
    if not m or m.group("major") is None:
        raise UnparseableVersionError(f"unrecognized {engine} version: {ver!r}")
    major = int(m.group("major"))
    minor = int(m.group("minor")) if m.group("minor") is not None else 0
    patch = int(m.group("patch")) if m.group("patch") is not None else None
    return EngineVersion(
        sort_key=(major, minor, patch or 0, _rds_release(m)),
        engine=engine, major=major, minor=minor, patch=patch, raw=ver,
        variant=ver[m.end():].strip("-. ").lower(),
    )


def _parse_mysql_mariadb(engine: str, ver: str) -> EngineVersion:
    """
    MySQL / MariaDB: the MAJOR is the major.minor PAIR (5.7, 8.0, 8.4; 10.6,
    10.11, 11.4), and the third component is the in-major release. So 8.0 -> 8.4
    is a MAJOR upgrade, while 8.0.36 -> 8.0.39 is a minor/patch upgrade within a
    major. To make the shared track-aware comparisons (is_major_outdated /
    is_outdated_minor, which key off (major, aurora_family) and sort_key) behave
    correctly, we encode:
        major         = the leading integer (5, 8, 10, 11)   [community major]
        aurora_family = the second component (7, 0, 4, 6, 11) [major-track disc.]
        minor/patch   = the third component (the in-major release)
    so the "major track" (major, aurora_family) is (8,0) vs (8,4) — distinct —
    and within a track the third component advances the version. aurora_family is
    reused purely as the engine-neutral "major-track discriminator" here (it is
    None for postgres, and the aurora track major for aurora-mysql).
    """
    m = _DOTTED_RE.match(ver)
    if not m or m.group("major") is None:
        raise UnparseableVersionError(f"unrecognized {engine} version: {ver!r}")
    major = int(m.group("major"))
    track = int(m.group("minor")) if m.group("minor") is not None else 0
    release = int(m.group("patch")) if m.group("patch") is not None else 0
    return EngineVersion(
        # Order by community major, then major-track (minor), then in-major release.
        sort_key=(major, track, release, _rds_release(m)),
        engine=engine, major=major, minor=release, patch=release,
        aurora_family=track, raw=ver,
    )


_AURORA_MYSQL_RE = re.compile(
    r"^(?P<base_major>\d+)\.(?P<base_minor>\d+)\.mysql_aurora\."
    r"(?P<t1>\d+)\.(?P<t2>\d+)\.(?P<t3>\d+)$"
)


def _parse_aurora_mysql(engine: str, ver: str) -> EngineVersion:
    """
    BASE.mysql_aurora.TRACK, e.g. 8.0.mysql_aurora.3.13.0 or
    5.7.mysql_aurora.2.12.6 or 8.4.mysql_aurora.8.4.7. major/minor = community
    base (8.0); the aurora track (3.13.0) drives ordering within that base.
    """
    m = _AURORA_MYSQL_RE.match(ver)
    if not m:
        # A short MySQL version such as "8.0" or "8.4" (the support-dates API's
        # MajorEngineVersion). It doesn't contain the Aurora major version, so
        # aurora_family is left unset instead of guessed; support dates are
        # matched on the MySQL version (see lifecycle.major_track_key).
        d = _DOTTED_RE.match(ver)
        if d and d.group("minor") is not None:
            base_major = int(d.group("major"))
            base_minor = int(d.group("minor"))
            patch = int(d.group("patch")) if d.group("patch") else 0
            return EngineVersion(
                sort_key=(base_major, base_minor, 0, 0, patch),
                engine=engine, major=base_major, minor=base_minor,
                patch=patch, aurora_family=None, raw=ver,
            )
        raise UnparseableVersionError(f"unrecognized aurora-mysql version: {ver!r}")
    base_major = int(m.group("base_major"))
    base_minor = int(m.group("base_minor"))
    t1, t2, t3 = int(m.group("t1")), int(m.group("t2")), int(m.group("t3"))
    # Order by community base first, then the full aurora track.
    return EngineVersion(
        sort_key=(base_major, base_minor, t1, t2, t3),
        engine=engine, major=base_major, minor=base_minor,
        patch=t3, aurora_family=t1, raw=ver,
    )


_DB2_RE = re.compile(
    r"^(?P<a>\d+)\.(?P<b>\d+)\.(?P<c>\d+)\.(?P<d>\d+)(?:\.sb(?P<sb>\d+))?(?:\.r(?P<r>\d+))?"
)


def _parse_db2(engine: str, ver: str) -> EngineVersion:
    """M.M.MOD.FIX.sbNNNNNNNN.rN — the sb special-build orders patches."""
    m = _DB2_RE.match(ver)
    if not m:
        raise UnparseableVersionError(f"unrecognized db2 version: {ver!r}")
    a, b, c, d = (int(m.group(g)) for g in ("a", "b", "c", "d"))
    sb = int(m.group("sb")) if m.group("sb") else 0
    r = int(m.group("r")) if m.group("r") else 0
    return EngineVersion(
        sort_key=(a, b, c, d, sb, r),
        engine=engine, major=a, minor=b, patch=c, raw=ver,
    )


_SQLSERVER_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<build>\d+)(?:\.(?P<rev>\d+))?(?:\.v(?P<v>\d+))?"
)


def _parse_sqlserver(engine: str, ver: str) -> EngineVersion:
    """M.MM.BUILD.REVISION.vN — build, then revision, then variant order it."""
    m = _SQLSERVER_RE.match(ver)
    if not m:
        raise UnparseableVersionError(f"unrecognized sqlserver version: {ver!r}")
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    build = int(m.group("build"))
    rev = int(m.group("rev")) if m.group("rev") else 0
    v = int(m.group("v")) if m.group("v") else 0
    return EngineVersion(
        sort_key=(major, minor, build, rev, v),
        engine=engine, major=major, minor=minor, patch=build, raw=ver,
    )


# Oracle: 19.0.0.0.ru-2026-04.rur-2026-04.r1  or  19.0.0.0.ru-2026-04.spb-1.r1
_ORACLE_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<b>\d+)\.(?P<c>\d+)\.(?P<d>\d+)"
    r"(?:\.ru-(?P<ru_y>\d{4})-(?P<ru_m>\d{2}))?"
    r"(?:\.(?:rur-(?P<rur_y>\d{4})-(?P<rur_m>\d{2})|spb-(?P<spb>\d+)))?"
    r"(?:\.r(?P<r>\d+))?"
)


def _parse_oracle(engine: str, ver: str) -> EngineVersion:
    """
    M.0.0.0.ru-YYYY-MM.(rur-YYYY-MM | spb-N).rN. Minors within a major order by
    RU year-month; at the same RU an SPB (RU + extra patches, released later)
    ranks above the plain RUR; then the rN revision. Tested against the version
    formats AWS documents for RDS for Oracle, not a live Oracle catalog.
    """
    m = _ORACLE_RE.match(ver)
    if not m or m.group("major") is None:
        raise UnparseableVersionError(f"unrecognized oracle version: {ver!r}")
    major = int(m.group("major"))
    ru_y = int(m.group("ru_y")) if m.group("ru_y") else 0
    ru_m = int(m.group("ru_m")) if m.group("ru_m") else 0
    # spb_rank: plain RUR = 0, SPB = 1 (SPB is newer/more-patched at same RU).
    spb_rank = 1 if m.group("spb") else 0
    spb_num = int(m.group("spb")) if m.group("spb") else 0
    r = int(m.group("r")) if m.group("r") else 0
    return EngineVersion(
        sort_key=(major, ru_y, ru_m, spb_rank, spb_num, r),
        engine=engine, major=major, minor=ru_m, patch=None, raw=ver,
    )


_PARSERS: Dict[str, Callable[[str, str], EngineVersion]] = {
    "dotted": _parse_dotted,
    "aurora-mysql": _parse_aurora_mysql,
    "mysql-mariadb": _parse_mysql_mariadb,
    "db2": _parse_db2,
    "sqlserver": _parse_sqlserver,
    "oracle": _parse_oracle,
}


def parse_version(engine: str, engine_version: str) -> EngineVersion:
    """
    Summary: Parse a version string into a normalized EngineVersion by
        dispatching to the correct per-engine parser.
    Args: engine (case-insensitive), engine_version.
    Inputs: engine, engine_version.
    Returns: EngineVersion with an engine-appropriate sort_key.
    Functions: _engine_family, per-engine parsers.
    Exceptions: UnparseableVersionError on empty/None/unrecognized input.
    """
    if engine is None or engine_version is None:
        raise UnparseableVersionError("engine and engine_version must not be None")
    eng = engine.strip().lower()
    ver = engine_version.strip()
    if not ver:
        raise UnparseableVersionError("empty engine_version")
    parser = _PARSERS[_engine_family(eng)]
    return parser(eng, ver)


def format_version(v: EngineVersion) -> str:
    """
    Summary: Format an EngineVersion back to a version string. Prefers the
        original `raw` (exact round-trip for all engines); falls back to
        major.minor[.patch] only when raw is absent.
    Args: v.
    Inputs: v.
    Returns: A version string.
    Functions: None.
    Exceptions: None.
    """
    if v.raw:
        return v.raw
    if v.patch is not None:
        return f"{v.major}.{v.minor}.{v.patch}"
    return f"{v.major}.{v.minor}"
