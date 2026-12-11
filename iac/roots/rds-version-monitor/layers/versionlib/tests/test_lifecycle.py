"""
Date: August 29, 2026
Summary: Tests for EOL determination, support windows, and outdated-minor
    detection. Covers ordering and not-outdated-at-latest-minor properties,
    plus example-based EOL scenarios.
Inputs: None.
Outputs: pytest test results.
"""

from datetime import date

from hypothesis import given
from hypothesis import strategies as st

from versionlib.models import EngineVersion, LifecycleEntry, LifecycleStatus
from versionlib.lifecycle import is_eol, is_outdated_minor, support_dates, on_extended_support


def _ev(engine, major, minor, patch=None):
    return EngineVersion(engine=engine, major=major, minor=minor, patch=patch, raw=f"{major}.{minor}")


def test_is_eol_status_and_support_windows():
    # Option A semantics: EOL = explicit EOL status, OR support fully ended
    # (EXTENDED-support end for eligible engines; STANDARD-support end for engines
    # with no extended window). A DB on extended support is NOT EOL.
    lc = {
        ("postgres", 11, None): LifecycleEntry("postgres", 11, status=LifecycleStatus.EOL),
        ("postgres", 12, None): LifecycleEntry(
            "postgres", 12,
            standard_support_end=date(2025, 2, 28),
            extended_support_end=date(2028, 2, 29),
        ),
        ("postgres", 16, None): LifecycleEntry("postgres", 16, status=LifecycleStatus.AVAILABLE),
        # Commercial engine: no extended-support window.
        ("sqlserver-ex", 15, None): LifecycleEntry(
            "sqlserver-ex", 15, standard_support_end=date(2024, 1, 1),
        ),
    }
    # Explicit EOL status.
    assert is_eol("postgres", _ev("postgres", 11, 0), lc) is True
    # PG 12: past standard-end but within extended window -> NOT EOL (on extended support).
    assert is_eol("postgres", _ev("postgres", 12, 19), lc, today=date(2026, 1, 1)) is False
    # PG 12: past EXTENDED-support end -> EOL.
    assert is_eol("postgres", _ev("postgres", 12, 19), lc, today=date(2028, 3, 1)) is True
    # Flag off: only explicit EOL status counts.
    assert is_eol("postgres", _ev("postgres", 12, 19), lc,
                  treat_standard_support_end_as_eol=False, today=date(2028, 3, 1)) is False
    # Available major, no dates -> not EOL.
    assert is_eol("postgres", _ev("postgres", 16, 2), lc) is False
    # Past standard-end with no extended window (MariaDB in practice; RDS
    # publishes no dates for SQL Server) -> EOL.
    assert is_eol("sqlserver-ex", _ev("sqlserver-ex", 15, 0), lc, today=date(2026, 1, 1)) is True
    # Unknown major -> not EOL.
    assert is_eol("postgres", _ev("postgres", 99, 0), lc) is False


def test_eol_and_extended_support_are_mutually_exclusive_for_eligible_engine():
    # Option A: within the extended window a DB is "on extended support" and NOT
    # EOL; only once extended support ends does it flip to EOL (and off extended).
    lc = {
        ("aurora-postgresql", 11, None): LifecycleEntry(
            "aurora-postgresql", 11,
            standard_support_end=date(2024, 2, 29),
            extended_support_end=date(2027, 3, 31),
        ),
    }
    v = _ev("aurora-postgresql", 11, 9)
    # In the extended window: on extended support, not EOL.
    mid = date(2026, 8, 29)
    assert on_extended_support("aurora-postgresql", v, lc, today=mid) is True
    assert is_eol("aurora-postgresql", v, lc, today=mid) is False
    # The end date is the last day of Extended Support (RDS returns it as
    # 23:59:59.999 UTC that day): still on extended support, not EOL.
    last_day = date(2027, 3, 31)
    assert on_extended_support("aurora-postgresql", v, lc, today=last_day) is True
    assert is_eol("aurora-postgresql", v, lc, today=last_day) is False
    # After extended support ends: EOL, no longer on extended support.
    after = date(2027, 4, 1)
    assert on_extended_support("aurora-postgresql", v, lc, today=after) is False
    assert is_eol("aurora-postgresql", v, lc, today=after) is True


def test_no_extended_window_is_eol_the_day_after_standard_support_ends():
    # MariaDB: standard-support end is the last supported day.
    lc = {("mariadb", 10, None): LifecycleEntry("mariadb", 10, standard_support_end=date(2025, 2, 28))}
    v = _ev("mariadb", 10, 5)
    assert is_eol("mariadb", v, lc, today=date(2025, 2, 28)) is False
    assert is_eol("mariadb", v, lc, today=date(2025, 3, 1)) is True


def test_support_dates_extended():
    lc = {
        ("aurora-mysql", 5, None): LifecycleEntry(
            "aurora-mysql", 5,
            standard_support_end=date(2024, 10, 31),
            extended_support_end=date(2027, 10, 31),
        )
    }
    sw = support_dates("aurora-mysql", _ev("aurora-mysql", 5, 7), lc)
    assert sw.standard_support_end == date(2024, 10, 31)
    assert sw.extended_support_end == date(2027, 10, 31)


def test_support_dates_coalesce_from_major_entry_when_minor_entry_dateless():
    # Reproduces the production bug: the catalog loop creates a dateless
    # minor-specific entry (engine, major, minor); the support-window loop stores
    # the real dates on the major-level entry (engine, major, None). A naive
    # "minor OR major" lookup returned the dateless minor entry and reported no
    # dates. support_dates must coalesce and surface the major-level dates.
    lc = {
        ("aurora-postgresql", 17, 7): LifecycleEntry(
            "aurora-postgresql", 17, minor=7, status=LifecycleStatus.AVAILABLE,
        ),  # dateless minor entry (from the version catalog)
        ("aurora-postgresql", 17, None): LifecycleEntry(
            "aurora-postgresql", 17, minor=None, status=LifecycleStatus.AVAILABLE,
            standard_support_end=date(2030, 2, 28),
            extended_support_end=date(2033, 2, 28),
        ),  # major-level entry carrying the dates
    }
    sw = support_dates("aurora-postgresql", _ev("aurora-postgresql", 17, 7), lc)
    assert sw.standard_support_end == date(2030, 2, 28)
    assert sw.extended_support_end == date(2033, 2, 28)


def test_on_extended_support_coalesces_from_major_entry():
    # Same shape as above, but for PG 11 which is currently on extended support.
    lc = {
        ("aurora-postgresql", 11, 9): LifecycleEntry(
            "aurora-postgresql", 11, minor=9, status=LifecycleStatus.AVAILABLE,
        ),  # dateless minor entry
        ("aurora-postgresql", 11, None): LifecycleEntry(
            "aurora-postgresql", 11, minor=None, status=LifecycleStatus.AVAILABLE,
            standard_support_end=date(2024, 2, 29),
            extended_support_end=date(2027, 3, 31),
        ),
    }
    assert on_extended_support(
        "aurora-postgresql", _ev("aurora-postgresql", 11, 9), lc, today=date(2026, 8, 29)
    ) is True


def test_on_extended_support_window():
    # PG 11: real dates from DescribeDBMajorEngineVersions.
    lc = {
        ("aurora-postgresql", 11, None): LifecycleEntry(
            "aurora-postgresql", 11,
            standard_support_end=date(2024, 2, 29),
            extended_support_end=date(2027, 3, 31),
        ),
        ("aurora-postgresql", 17, None): LifecycleEntry(
            "aurora-postgresql", 17,
            standard_support_end=date(2030, 2, 28),
            extended_support_end=date(2033, 2, 28),
        ),
    }
    pg11 = _ev("aurora-postgresql", 11, 9)
    pg17 = _ev("aurora-postgresql", 17, 4)
    # Between standard-end and extended-end -> on extended support.
    assert on_extended_support("aurora-postgresql", pg11, lc, today=date(2026, 8, 29)) is True
    # Still within standard support -> not on extended support.
    assert on_extended_support("aurora-postgresql", pg17, lc, today=date(2026, 8, 29)) is False
    # Before standard support ends for PG11 -> not yet on extended.
    assert on_extended_support("aurora-postgresql", pg11, lc, today=date(2024, 1, 1)) is False
    # After extended support ends for PG11 -> no longer on extended (EOL territory).
    assert on_extended_support("aurora-postgresql", pg11, lc, today=date(2027, 4, 1)) is False


def test_on_extended_support_boundaries():
    lc = {
        ("mysql", 5, None): LifecycleEntry(
            "mysql", 5,
            standard_support_end=date(2024, 2, 29),
            extended_support_end=date(2027, 2, 28),
        )
    }
    v = _ev("mysql", 5, 7)
    # Standard-end day itself is NOT yet extended (strict >): still standard.
    assert on_extended_support("mysql", v, lc, today=date(2024, 2, 29)) is False
    # Day after standard-end -> extended begins.
    assert on_extended_support("mysql", v, lc, today=date(2024, 3, 1)) is True
    # Extended-end day itself is still within extended (inclusive <=).
    assert on_extended_support("mysql", v, lc, today=date(2027, 2, 28)) is True


def test_on_extended_support_commercial_engine_never_true():
    # SQL Server (commercial) has no extended-support window -> always False,
    # even with a standard_support_end set.
    lc = {
        ("sqlserver-ex", 15, None): LifecycleEntry(
            "sqlserver-ex", 15, standard_support_end=date(2024, 1, 1),
            extended_support_end=None,
        )
    }
    v = _ev("sqlserver-ex", 15, 0)
    assert on_extended_support("sqlserver-ex", v, lc, today=date(2026, 8, 29)) is False


def test_on_extended_support_unknown_version_is_false():
    assert on_extended_support("postgres", _ev("postgres", 99, 0), {}, today=date(2026, 8, 29)) is False


def test_outdated_minor_threshold_zero_flags_any_newer_build():
    # Threshold 0: any newer build in the same major track = outdated.
    from versionlib import parse_version
    pg_avail = [parse_version("postgres", v) for v in ["17.7", "17.10"]]
    assert is_outdated_minor("postgres", parse_version("postgres", "17.7"), pg_avail, threshold=0) is True
    assert is_outdated_minor("postgres", parse_version("postgres", "17.10"), pg_avail, threshold=0) is False


def test_outdated_minor_aurora_mysql_uses_track_not_community_minor():
    # Regression: Aurora MySQL 8.0.mysql_aurora.3.04.0 and ...3.13.0 both parse to
    # minor=0 (community base 8.0). The OLD minor-integer subtraction reported them
    # equal (not outdated) — wrong. The fix counts newer builds by sort_key within
    # the (major, aurora_family) track, so 3.04 is correctly outdated vs 3.13.
    from versionlib import parse_version
    avail = [parse_version("aurora-mysql", v) for v in
             ["8.0.mysql_aurora.3.04.0", "8.0.mysql_aurora.3.13.0"]]
    old = parse_version("aurora-mysql", "8.0.mysql_aurora.3.04.0")
    new = parse_version("aurora-mysql", "8.0.mysql_aurora.3.13.0")
    assert is_outdated_minor("aurora-mysql", old, avail, threshold=0) is True
    assert is_outdated_minor("aurora-mysql", new, avail, threshold=0) is False
    # The 8.4.x track is a DIFFERENT major track (aurora_family differs) and must
    # not be counted as a "newer minor" of the 8.0.x/3.x track.
    mixed = avail + [parse_version("aurora-mysql", "8.4.mysql_aurora.8.4.0")]
    assert is_outdated_minor("aurora-mysql", new, mixed, threshold=0) is False


def _aurora_mysql_key(raw):
    from versionlib import parse_version
    from versionlib.lifecycle import major_track_key
    return major_track_key("aurora-mysql", parse_version("aurora-mysql", raw))


def test_aurora_mysql_support_dates_are_matched_on_mysql_version():
    """The support-dates API's short version ("8.4") and a running version from
       the same release ("8.4.mysql_aurora.8.4.10") produce the same key, with no
       table of versions. Different MySQL versions never share a key."""
    assert _aurora_mysql_key("5.7") == _aurora_mysql_key("5.7.mysql_aurora.2.12.6")
    assert _aurora_mysql_key("8.0") == _aurora_mysql_key("8.0.mysql_aurora.3.10.0")
    assert _aurora_mysql_key("8.4") == _aurora_mysql_key("8.4.mysql_aurora.8.4.10")
    # A future release works with no code change.
    assert _aurora_mysql_key("9.7") == _aurora_mysql_key("9.7.mysql_aurora.9.7.0")
    assert len({_aurora_mysql_key(v) for v in ("5.7", "8.0", "8.4", "9.7")}) == 4


def test_aurora_mysql_8_0_and_8_4_each_get_their_own_support_dates():
    """Regression: 8.0's and 8.4's support windows used to share one key, so 8.4
       databases found no dates and 8.0 databases could get 8.4's dates."""
    from versionlib import parse_version
    lifecycle = {
        _aurora_mysql_key("8.0"): LifecycleEntry(
            engine="aurora-mysql", major=8, minor=None, status=LifecycleStatus.AVAILABLE,
            standard_support_end=date(2028, 4, 30), extended_support_end=date(2031, 4, 30)),
        _aurora_mysql_key("8.4"): LifecycleEntry(
            engine="aurora-mysql", major=8, minor=None, status=LifecycleStatus.AVAILABLE,
            standard_support_end=date(2032, 4, 30), extended_support_end=date(2035, 4, 30)),
    }
    v3 = parse_version("aurora-mysql", "8.0.mysql_aurora.3.10.0")
    v84 = parse_version("aurora-mysql", "8.4.mysql_aurora.8.4.10")
    assert support_dates("aurora-mysql", v3, lifecycle).standard_support_end == date(2028, 4, 30)
    assert support_dates("aurora-mysql", v84, lifecycle).standard_support_end == date(2032, 4, 30)
    # Between 8.0's and 8.4's standard-support end, only 8.0 is on Extended Support.
    day = date(2029, 1, 1)
    assert on_extended_support("aurora-mysql", v3, lifecycle, today=day) is True
    assert on_extended_support("aurora-mysql", v84, lifecycle, today=day) is False
    # After 8.0's extended support ends, only 8.0 is EOL.
    day = date(2031, 6, 1)
    assert is_eol("aurora-mysql", v3, lifecycle, today=day) is True
    assert is_eol("aurora-mysql", v84, lifecycle, today=day) is False


def test_not_outdated_at_latest_minor():
    """A version equal to the latest minor of its major is not outdated."""
    available = [_ev("mysql", 8, m) for m in range(0, 10)]
    assert is_outdated_minor("mysql", _ev("mysql", 8, 9), available, threshold=3) is False
    assert is_outdated_minor("mysql", _ev("mysql", 8, 2), available, threshold=3) is True


@given(st.integers(min_value=0, max_value=50), st.integers(min_value=0, max_value=10))
def test_ordering_max_is_latest(latest_minor, threshold):
    """max() over same-major versions yields the newest; outdated iff gap>threshold."""
    available = [_ev("postgres", 15, m) for m in range(0, latest_minor + 1)]
    current = _ev("postgres", 15, 0)
    outdated = is_outdated_minor("postgres", current, available, threshold=threshold)
    assert outdated == (latest_minor - 0 > threshold)
