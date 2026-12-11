"""
Date: August 29, 2026
Summary: Example-based and property-based tests for versionlib parsing/formatting.
    Covers round-trip and deterministic/total-parse properties, plus
    example cases for every supported engine.
Inputs: None.
Outputs: pytest test results.
"""

import pytest
from hypothesis import given

from generators import dotted_versions, aurora_mysql_versions, mysql_mariadb_versions
from versionlib import parse_version, format_version
from versionlib.parsing import UnparseableVersionError


# ---- Example-based (pin concrete known scenarios per engine) ----

@pytest.mark.parametrize(
    "engine,version,major,minor",
    [
        ("postgres", "16.2", 16, 2),
        ("postgres", "12.19", 12, 19),
        ("postgres", "9.6", 9, 6),
        ("aurora-postgresql", "15.4", 15, 4),
        # MySQL/MariaDB: major is the major.minor PAIR, 3rd component is release,
        # so `minor` (the in-major release) is 36 / 6, not the track (0 / 11).
        ("mysql", "8.0.36", 8, 36),
        ("mariadb", "10.11.6", 10, 6),
        ("sqlserver-ee", "15.00.4322.2.v1", 15, 0),
        ("oracle-ee", "19.0.0.0.ru-2023-10.rur-2023-10.r1", 19, 10),
        ("db2-se", "11.5.9.0.sb00039210.r1", 11, 5),
    ],
)
def test_parse_examples(engine, version, major, minor):
    ev = parse_version(engine, version)
    assert ev.major == major
    assert ev.minor == minor


def test_parse_aurora_mysql_v2_and_v3():
    v2 = parse_version("aurora-mysql", "5.7.mysql_aurora.2.11.4")
    assert (v2.major, v2.minor, v2.aurora_family) == (5, 7, 2)
    v3 = parse_version("aurora-mysql", "8.0.mysql_aurora.3.05.2")
    assert (v3.major, v3.minor, v3.aurora_family) == (8, 0, 3)
    v84 = parse_version("aurora-mysql", "8.4.mysql_aurora.8.4.10")
    assert (v84.major, v84.minor, v84.aurora_family) == (8, 4, 8)


def test_parse_aurora_mysql_short_version_does_not_guess_aurora_major():
    """A short MySQL version from the support-dates API ("8.0", "8.4") keeps its
       MySQL version, and the Aurora major version is left unset, not guessed."""
    for raw, (major, minor) in {"5.7": (5, 7), "8.0": (8, 0), "8.4": (8, 4), "9.7": (9, 7)}.items():
        ev = parse_version("aurora-mysql", raw)
        assert (ev.major, ev.minor, ev.aurora_family) == (major, minor, None), raw


def test_parse_mysql_mariadb_major_is_pair():
    # MySQL/MariaDB: the major is the major.minor pair, encoded as
    # major + aurora_family (the major-track discriminator); the 3rd component is
    # the in-major release. So 8.0 and 8.4 are DIFFERENT major tracks.
    m80 = parse_version("mysql", "8.0.36")
    m84 = parse_version("mysql", "8.4.2")
    assert (m80.major, m80.aurora_family) == (8, 0)
    assert (m84.major, m84.aurora_family) == (8, 4)
    # Ordering: 8.0.36 < 8.0.39 < 8.4.2 (major track advances past release).
    assert parse_version("mysql", "8.0.36") < parse_version("mysql", "8.0.39")
    assert parse_version("mysql", "8.0.39") < parse_version("mysql", "8.4.2")
    # MariaDB likewise: 10.6 / 10.11 / 11.4 are distinct major tracks.
    assert parse_version("mariadb", "10.6.14") < parse_version("mariadb", "10.11.5")
    assert parse_version("mariadb", "10.11.5") < parse_version("mariadb", "11.4.2")


@pytest.mark.parametrize("bad", ["", "   ", "not-a-version", "vX.Y"])
def test_parse_rejects_garbage(bad):
    with pytest.raises(UnparseableVersionError):
        parse_version("postgres", bad)


# ---- Property-based ----

@given(dotted_versions())
def test_roundtrip_dotted(triple):
    """Parse then format is idempotent on the parsed form."""
    engine, raw, _ = triple
    ev = parse_version(engine, raw)
    reparsed = parse_version(engine, format_version(ev))
    assert (reparsed.major, reparsed.minor, reparsed.patch) == (ev.major, ev.minor, ev.patch)


@given(mysql_mariadb_versions())
def test_roundtrip_mysql_mariadb(triple):
    """MySQL/MariaDB parse->format is idempotent, and the major track
       (major, aurora_family) is preserved across the round-trip."""
    engine, raw, _ = triple
    ev = parse_version(engine, raw)
    reparsed = parse_version(engine, format_version(ev))
    assert (reparsed.major, reparsed.aurora_family, reparsed.minor) == (
        ev.major, ev.aurora_family, ev.minor
    )


@given(aurora_mysql_versions())
def test_roundtrip_aurora(triple):
    """aurora-mysql dual form round-trips via raw preservation."""
    engine, raw, _ = triple
    ev = parse_version(engine, raw)
    assert parse_version(engine, format_version(ev)).aurora_family == ev.aurora_family


@given(dotted_versions())
def test_parse_deterministic(triple):
    """Parsing is deterministic and total on valid inputs."""
    engine, raw, _ = triple
    a = parse_version(engine, raw)
    b = parse_version(engine, raw)
    assert a == b


def test_extended_support_releases_are_ordered_by_their_date():
    """RDS Extended Support releases share a version and differ only by the
       "-rds.YYYYMMDD" date; a later date is a newer release, and every one is
       newer than the plain version."""
    for engine, versions in {
        "postgres": ["12.22", "12.22-rds.20250220", "12.22-rds.20260820"],
        "mysql": ["5.7.44", "5.7.44-rds.20240408", "5.7.44-rds.20250103"],
    }.items():
        parsed = [parse_version(engine, v) for v in versions]
        assert parsed == sorted(parsed) and len(set(parsed)) == 3, engine
        assert parse_version(engine, versions[2].upper()) == parsed[2]
