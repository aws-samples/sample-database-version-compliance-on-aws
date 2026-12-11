"""
Date: August 29, 2026
Summary: Tests for is_major_outdated: a version counts as major-outdated
    when a newer major track exists, including Aurora MySQL track ordering.
Inputs: None.
Outputs: pytest test results.
"""

from versionlib.models import EngineVersion


def _ev(major, minor):
    return EngineVersion(engine="postgres", major=major, minor=minor, raw=f"{major}.{minor}")


# --- is_major_outdated: not on the latest available major (no threshold) ---

from versionlib import is_major_outdated


def test_is_major_outdated_true_when_higher_major_exists():
    available = [_ev(15, 4), _ev(16, 2)]
    assert is_major_outdated("postgres", _ev(15, 4), available) is True   # 16 exists
    assert is_major_outdated("postgres", _ev(16, 2), available) is False  # on latest major


def test_is_major_outdated_false_when_no_versions():
    assert is_major_outdated("postgres", _ev(15, 4), []) is False


def test_is_major_outdated_aurora_mysql_uses_track_not_community_major():
    # Regression: Aurora MySQL 8.0.mysql_aurora.3.x and 8.4.mysql_aurora.8.4.x
    # both parse to community major=8, so a plain `major` compare wrongly calls
    # the 3.x track "up to date" even though 8.4 is a newer major track. The fix
    # orders by (major, aurora_family): 3.x -> (8,3), 8.4.x -> (8,8), so (8,3) is
    # correctly behind (8,8).
    from versionlib import parse_version
    avail = [parse_version("aurora-mysql", v) for v in
             ["8.0.mysql_aurora.3.04.0", "8.0.mysql_aurora.3.13.0", "8.4.mysql_aurora.8.4.0"]]
    old = parse_version("aurora-mysql", "8.0.mysql_aurora.3.04.0")
    newest = parse_version("aurora-mysql", "8.4.mysql_aurora.8.4.0")
    assert is_major_outdated("aurora-mysql", old, avail) is True
    assert is_major_outdated("aurora-mysql", newest, avail) is False


def test_limitless_versions_are_only_compared_with_limitless_versions():
    # Aurora PostgreSQL Limitless uses versions like "16.6-limitless" and can't
    # move to a standard version, so standard 16.x/17.x builds don't make a
    # Limitless cluster outdated, and a Limitless target is never a standard one.
    from versionlib import parse_version, is_outdated_minor, latest_minor_upgrade
    eng = "aurora-postgresql"
    avail = [parse_version(eng, v) for v in ["16.4-limitless", "16.6-limitless", "16.4", "16.8", "17.4"]]
    newest_limitless = parse_version(eng, "16.6-limitless")
    old_limitless = parse_version(eng, "16.4-limitless")
    assert newest_limitless.variant == "limitless" and parse_version(eng, "16.8").variant == ""
    assert is_major_outdated(eng, newest_limitless, avail) is False
    assert is_outdated_minor(eng, newest_limitless, avail) is False
    assert latest_minor_upgrade(eng, newest_limitless, {}, avail) == "Up to Date Minor"
    assert is_outdated_minor(eng, old_limitless, avail) is True
    assert latest_minor_upgrade(eng, old_limitless, {}, avail) == "16.6-limitless"
    # Standard versions are still compared with standard versions only.
    standard = parse_version(eng, "16.4")
    assert latest_minor_upgrade(eng, standard, {}, avail) == "16.8"
    assert is_major_outdated(eng, standard, avail) is True
    # An Extended Support release isn't a variant.
    assert parse_version("postgres", "12.22-rds.20250220").variant == ""
