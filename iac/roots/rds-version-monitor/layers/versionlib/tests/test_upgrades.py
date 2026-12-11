"""
Date: August 29, 2026
Summary: Tests for upgrades.py. MAJOR upgrade targets are selected from RDS
    ValidUpgradeTarget data (newest major target, "" when none offered, "Err"
    when the version is not in the authoritative data). The ValidUpgradeTarget
    map is keyed by the FULL version string (engine, raw) — because
    (engine, major, minor) is not unique per catalog entry (e.g. all
    aurora-mysql 8.0.mysql_aurora.3.xx.y share major=8/minor=0, which previously
    collided and blanked the result). MINOR upgrade is CATALOG-based: it returns
    the newest available build within the current major from the engine-version
    catalog (`available`), or "Up to Date Minor" when the DB is already on the
    newest build in its major, or "Err" when the catalog has no entries for the
    engine/major. This differs from ValidUpgradeTarget because some engines
    (e.g. SQL Server) expose no minor entries in ValidUpgradeTarget even when the
    DB is fully current within its major. Uses real version strings from the API.
Inputs: None.
Outputs: pytest test results.
"""

from versionlib import parse_version, latest_minor_upgrade, latest_major_upgrade
from versionlib.upgrades import ERR, UP_TO_DATE_MINOR


def _ev(engine, v):
    return parse_version(engine, v)


def _catalog(engine, versions):
    return [parse_version(engine, v) for v in versions]


def test_postgres_minor_from_catalog_and_major_from_targets():
    current = _ev("postgres", "16.11")
    targets = {
        ("postgres", "16.11"): [
            ("16.12", False), ("16.13", False), ("16.14", False), ("16.15", False),
            ("17.9", True), ("18.6", True),
        ]
    }
    # Minor is catalog-based: newest same-major build is 16.15.
    available = _catalog("postgres", ["16.11", "16.12", "16.13", "16.14", "16.15", "17.9", "18.6"])
    assert latest_minor_upgrade("postgres", current, targets, available) == "16.15"
    assert latest_major_upgrade("postgres", current, targets, []) == "18.6"


def test_aurora_mysql_minor_from_catalog_major_from_targets():
    # Real data: 8.0.mysql_aurora.3.04.0. Major target 8.4 comes from
    # ValidUpgradeTarget; minor comes from the catalog of same-major builds.
    current = _ev("aurora-mysql", "8.0.mysql_aurora.3.04.0")
    targets = {
        ("aurora-mysql", "8.0.mysql_aurora.3.04.0"): [
            ("8.4.mysql_aurora.8.4.7", True),
        ],
    }
    available = _catalog("aurora-mysql", [
        "8.0.mysql_aurora.3.04.0", "8.0.mysql_aurora.3.04.1", "8.0.mysql_aurora.3.04.2",
        "8.0.mysql_aurora.3.08.0", "8.0.mysql_aurora.3.08.2", "8.0.mysql_aurora.3.10.5",
        "8.0.mysql_aurora.3.12.0", "8.0.mysql_aurora.3.13.0",
        "8.4.mysql_aurora.8.4.7",
    ])
    # Newest same-major (major=8) build in the catalog is 3.13.0.
    assert latest_minor_upgrade("aurora-mysql", current, targets, available) == "8.0.mysql_aurora.3.13.0"
    assert latest_major_upgrade("aurora-mysql", current, targets, []) == "8.4.mysql_aurora.8.4.7"


def test_sqlserver_current_within_major_is_up_to_date_minor():
    # Real data: sqlserver-ex 15.00.4480.2.v1 is the newest build in major 15.
    # ValidUpgradeTarget offers only major targets (16.x, 17.x), so the minor
    # column would be blank under target-based logic; catalog-based logic reports
    # "Up to Date Minor" because it is already the newest 15.x build.
    current = _ev("sqlserver-ex", "15.00.4480.2.v1")
    targets = {
        ("sqlserver-ex", "15.00.4480.2.v1"): [
            ("16.00.4265.3.v1", True), ("17.00.4045.5.v1", True),
            ("17.00.4055.5.v1", True), ("17.00.4065.4.v1", True),
        ]
    }
    available = _catalog("sqlserver-ex", [
        "15.00.4435.7.v1", "15.00.4445.1.v1", "15.00.4470.1.v1", "15.00.4480.2.v1",
        "16.00.4265.3.v1", "17.00.4065.4.v1",
    ])
    assert latest_minor_upgrade("sqlserver-ex", current, targets, available) == UP_TO_DATE_MINOR
    assert latest_major_upgrade("sqlserver-ex", current, targets, []) == "17.00.4065.4.v1"


def test_sqlserver_behind_within_major_shows_newest_build():
    # Same engine, but current is an older 15.x build -> newest 15.x build is the target.
    current = _ev("sqlserver-ex", "15.00.4435.7.v1")
    available = _catalog("sqlserver-ex", [
        "15.00.4435.7.v1", "15.00.4445.1.v1", "15.00.4470.1.v1", "15.00.4480.2.v1",
    ])
    assert latest_minor_upgrade("sqlserver-ex", current, {}, available) == "15.00.4480.2.v1"


def test_db2_minor_from_catalog_major_from_targets():
    current = _ev("db2-se", "11.5.9.0.sb00039210.r1")
    targets = {
        ("db2-se", "11.5.9.0.sb00039210.r1"): [
            ("12.1.4.0.sb00085812.r1", True),
        ]
    }
    available = _catalog("db2-se", [
        "11.5.9.0.sb00039210.r1", "11.5.9.0.sb00050315.r1", "11.5.9.0.sb00090009.r1",
        "12.1.4.0.sb00085812.r1",
    ])
    # Newest same-major (major=11) build ordered by sb build is sb00090009.
    assert latest_minor_upgrade("db2-se", current, targets, available) == "11.5.9.0.sb00090009.r1"
    assert latest_major_upgrade("db2-se", current, targets, []) == "12.1.4.0.sb00085812.r1"


def test_minor_no_catalog_entries_returns_err():
    # No catalog versions for this engine/major -> Err.
    current = _ev("postgres", "12.4")
    assert latest_minor_upgrade("postgres", current, {}, []) == ERR


def test_major_version_not_in_targets_returns_err():
    # 12.4 aged out: not present in the authoritative map -> Err (no guessing).
    current = _ev("postgres", "12.4")
    assert latest_major_upgrade("postgres", current, {}, []) == ERR


def test_older_extended_support_release_is_outdated_minor():
    from versionlib.lifecycle import is_outdated_minor
    from versionlib.upgrades import latest_minor_upgrade
    catalog = [parse_version("postgres", v)
               for v in ["12.22-rds.20250220", "12.22-rds.20260820", "17.5"]]
    old = parse_version("postgres", "12.22-rds.20250220")
    new = parse_version("postgres", "12.22-rds.20260820")
    assert latest_minor_upgrade("postgres", old, {}, catalog) == "12.22-rds.20260820"
    assert is_outdated_minor("postgres", old, catalog)
    assert latest_minor_upgrade("postgres", new, {}, catalog) == "Up to Date Minor"
    assert not is_outdated_minor("postgres", new, catalog)
