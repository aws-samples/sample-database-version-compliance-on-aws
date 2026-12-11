"""
Date: August 29, 2026
Summary: Per-engine parsing + ordering tests using REAL version strings pulled
    from the RDS describe-db-engine-versions API (aurora-mysql, db2-se, sqlserver,
    mariadb) plus AWS-documented Oracle samples. Verifies the engine-dispatch
    registry orders each engine's versions correctly via EngineVersion.sort_key
    (the bug that made Aurora MySQL/Db2/Oracle mis-sort).
Inputs: None.
Outputs: pytest test results.
"""

from versionlib import parse_version, format_version


def _latest(engine, versions):
    return max(parse_version(engine, v) for v in versions)


def test_aurora_mysql_track_ordering():
    # Real list segment for the 8.0 base.
    versions = [
        "8.0.mysql_aurora.3.04.0", "8.0.mysql_aurora.3.04.6",
        "8.0.mysql_aurora.3.08.2", "8.0.mysql_aurora.3.10.5",
        "8.0.mysql_aurora.3.12.0", "8.0.mysql_aurora.3.13.0",
    ]
    assert _latest("aurora-mysql", versions).raw == "8.0.mysql_aurora.3.13.0"
    # 3.13.0 must sort above 3.04.x (the previously-broken case).
    assert parse_version("aurora-mysql", "8.0.mysql_aurora.3.13.0") > \
           parse_version("aurora-mysql", "8.0.mysql_aurora.3.04.6")
    # community base still exposed as major/minor 8/0
    ev = parse_version("aurora-mysql", "8.0.mysql_aurora.3.13.0")
    assert (ev.major, ev.minor) == (8, 0)
    assert format_version(ev) == "8.0.mysql_aurora.3.13.0"  # raw round-trip


def test_aurora_mysql_v2_vs_v3_bases():
    v2 = parse_version("aurora-mysql", "5.7.mysql_aurora.2.12.6")
    v3 = parse_version("aurora-mysql", "8.0.mysql_aurora.3.04.0")
    assert v3 > v2  # 8.0 base newer than 5.7 base


def test_db2_sb_build_ordering():
    versions = [
        "11.5.9.0.sb00039210.r1", "11.5.9.0.sb00050315.r1",
        "11.5.9.0.sb00090009.r1", "12.1.4.0.sb00085812.r1",
    ]
    latest = _latest("db2-se", versions)
    assert latest.raw == "12.1.4.0.sb00085812.r1"  # 12.1 > 11.5
    # within 11.5.9.0, higher sb wins
    assert parse_version("db2-se", "11.5.9.0.sb00090009.r1") > \
           parse_version("db2-se", "11.5.9.0.sb00039210.r1")


def test_sqlserver_build_and_revision_ordering():
    versions = [
        "16.00.4265.3.v1", "17.00.4045.5.v1", "17.00.4055.5.v1", "17.00.4065.4.v1",
    ]
    assert _latest("sqlserver-ex", versions).raw == "17.00.4065.4.v1"
    # revision tiebreak within same build
    assert parse_version("sqlserver-ee", "17.00.4065.5.v1") > \
           parse_version("sqlserver-ee", "17.00.4065.4.v1")


def test_mariadb_plain_semver():
    versions = ["10.5.28", "10.11.18", "11.4.10", "12.3.2"]
    assert _latest("mariadb", versions).raw == "12.3.2"


def test_oracle_documented_ru_ordering():
    # AWS-documented samples (Oracle not available in-region; documented-format).
    older = parse_version("oracle-ee", "21.0.0.0.ru-2023-07.rur-2023-07.r1")
    newer = parse_version("oracle-ee", "21.0.0.0.ru-2023-10.rur-2023-10.r1")
    assert newer > older  # RU date orders minors
    # SPB ranks above the plain RUR at the same RU date.
    rur = parse_version("oracle-ee", "19.0.0.0.ru-2026-04.rur-2026-04.r1")
    spb = parse_version("oracle-ee", "19.0.0.0.ru-2026-04.spb-1.r1")
    assert spb > rur


def test_unknown_engine_uses_dotted_fallback():
    # An engine we don't special-case still parses via the dotted parser.
    ev = parse_version("neptune", "1.3.2")
    assert (ev.major, ev.minor, ev.patch) == (1, 3, 2)
