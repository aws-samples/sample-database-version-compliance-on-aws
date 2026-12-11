"""
Date: August 29, 2026
Summary: Reusable Hypothesis strategies (domain generators) that produce
    realistic EngineVersion values and version strings across supported engines.
Inputs: None.
Outputs: Hypothesis strategies used by the property-based tests.
"""

from hypothesis import strategies as st

from versionlib.models import EngineVersion

# Engines whose versions really are plain MAJOR.MINOR[.PATCH] and route to the
# dotted parser. sqlserver/oracle/db2 have their own strict parsers (build/RU/sb
# segments) and are exercised by test_engine_ordering.py with real strings.
# Engines whose MAJOR is the integer and .MINOR is a true minor -> dotted parser.
DOTTED_ENGINES = [
    "postgres",
    "aurora-postgresql",
]

# MySQL/MariaDB: MAJOR is the major.minor PAIR; the 3rd component is the release.
MYSQL_MARIADB_ENGINES = [
    "mysql",
    "mariadb",
]


@st.composite
def dotted_versions(draw, engine=None):
    """Generate a (engine, version_string, EngineVersion) triple for dotted engines
       (postgres / aurora-postgresql: integer major, true minor)."""
    eng = engine or draw(st.sampled_from(DOTTED_ENGINES))
    major = draw(st.integers(min_value=1, max_value=30))
    minor = draw(st.integers(min_value=0, max_value=40))
    has_patch = draw(st.booleans())
    patch = draw(st.integers(min_value=0, max_value=99)) if has_patch else None
    raw = f"{major}.{minor}.{patch}" if patch is not None else f"{major}.{minor}"
    ev = EngineVersion(engine=eng, major=major, minor=minor, patch=patch, raw=raw)
    return (eng, raw, ev)


@st.composite
def mysql_mariadb_versions(draw, engine=None):
    """Generate a (engine, version_string, EngineVersion) triple for MySQL/MariaDB,
       where the major is the major.minor pair and the 3rd component is the release.
       The reference EngineVersion mirrors _parse_mysql_mariadb: aurora_family holds
       the major-track (second component) and minor/patch hold the release."""
    eng = engine or draw(st.sampled_from(MYSQL_MARIADB_ENGINES))
    major = draw(st.integers(min_value=1, max_value=30))
    track = draw(st.integers(min_value=0, max_value=40))
    release = draw(st.integers(min_value=0, max_value=99))
    raw = f"{major}.{track}.{release}"
    ev = EngineVersion(
        sort_key=(major, track, release, 0),
        engine=eng, major=major, minor=release, patch=release,
        aurora_family=track, raw=raw,
    )
    return (eng, raw, ev)


@st.composite
def aurora_mysql_versions(draw):
    """Generate an aurora-mysql dual-form version triple."""
    fam = draw(st.sampled_from([2, 3]))
    base_major, base_minor = (5, 7) if fam == 2 else (8, 0)
    a = draw(st.integers(min_value=0, max_value=20))
    b = draw(st.integers(min_value=0, max_value=20))
    raw = f"{base_major}.{base_minor}.mysql_aurora.{fam}.{a}.{b}"
    ev = EngineVersion(
        engine="aurora-mysql",
        major=base_major,
        minor=base_minor,
        patch=b,
        aurora_family=fam,
        raw=raw,
    )
    return ("aurora-mysql", raw, ev)
