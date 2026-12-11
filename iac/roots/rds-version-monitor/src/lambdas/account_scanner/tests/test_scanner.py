"""
Date: August 29, 2026
Summary: Tests for the Account Scanner's pure logic: summarize (counts
    invariant) and compliance-record serialization round-trip. Avoids AWS
    calls by testing the pure functions directly.
Inputs: None.
Outputs: pytest test results.
"""

import json

from hypothesis import given
from hypothesis import strategies as st

import index


def _record(eol: str, outdated: str, major: str = "false", engine: str = "postgres"):
    return {
        "AccountId": "222222222222",
        "ResourceId": f"db-{eol}-{outdated}-{major}-{engine}",
        "Engine": engine,
        "ResourceType": "instance",
        "EngineVersion": "12.4",
        "MajorVersion": "12",
        "MinorVersion": "4",
        "IsEOL": eol,
        "IsOutdatedMinor": outdated,
        "IsMajorOutdated": major,
        "LatestMinorUpgrade": "12.19",
        "LatestMajorUpgrade": "16.4",
        "LastChecked": "2026-08-29T00:00:00+00:00",
        "ResourceARN": "arn:aws:rds:us-east-1:222222222222:db:x",
        "Region": "us-east-1",
        "InstanceClass": "db.r5.large",
        "MultiAZ": False,
    }


def test_summarize_empty():
    s = index.summarize("222222222222", [], [])
    assert s["total"] == 0
    assert s["buckets"]["upToDate"] == 0
    assert s["eolCount"] == 0


def test_summarize_counts_and_buckets_example():
    records = [
        _record("true", "false", "false"),   # EOL wins -> eol bucket
        _record("false", "true", "false"),   # minorOnly
        _record("false", "false", "true"),   # majorOnly
        _record("false", "true", "true"),    # minorAndMajor (double dip)
        _record("false", "false", "false"),  # upToDate
    ]
    s = index.summarize("222222222222", records, [])
    assert s["total"] == 5
    # Raw alarm counts (independent, a DB counts in each category it's in).
    assert s["eolCount"] == 1
    assert s["outdatedMinorCount"] == 2      # the two IsOutdatedMinor=true rows
    assert s["outdatedMajorCount"] == 2      # the two IsMajorOutdated=true rows
    # Mutually-exclusive buckets sum to total.
    b = s["buckets"]
    assert b == {"eol": 1, "minorOnly": 1, "majorOnly": 1, "minorAndMajor": 1, "upToDate": 1}
    assert sum(b.values()) == s["total"]


def test_eol_wins_over_minor_and_major():
    # A DB that is EOL AND minor AND major outdated buckets as EOL only.
    s = index.summarize("222222222222", [_record("true", "true", "true")], [])
    assert s["buckets"]["eol"] == 1
    assert s["buckets"]["minorAndMajor"] == 0


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["true", "false"]),
            st.sampled_from(["true", "false"]),
            st.sampled_from(["true", "false"]),
        ),
        max_size=50,
    )
)
def test_buckets_sum_to_total(flags):
    """Mutually-exclusive buckets always sum to total; counts bounded."""
    records = [_record(e, o, m) for (e, o, m) in flags]
    s = index.summarize("222222222222", records, [])
    assert s["total"] == len(records)
    assert sum(s["buckets"].values()) == s["total"]
    assert 0 <= s["eolCount"] <= s["total"]
    assert 0 <= s["outdatedMinorCount"] <= s["total"]
    assert 0 <= s["outdatedMajorCount"] <= s["total"]


@given(st.sampled_from(["true", "false"]), st.sampled_from(["true", "false"]),
       st.sampled_from(["true", "false"]))
def test_record_json_roundtrip(eol, outdated, major):
    """A compliance record survives a JSON serialize/deserialize round-trip."""
    rec = _record(eol, outdated, major)
    assert json.loads(json.dumps(rec)) == rec


# --- iter_resources refactor: single normalized loop over clusters + instances ---

class _FakePaginator:
    def __init__(self, pages):
        self._pages = pages

    def paginate(self, **kwargs):
        self.kwargs = kwargs
        return iter(self._pages)


class _FakeRds:
    """Minimal stand-in for a boto3 RDS client's get_paginator()."""

    def __init__(self, clusters, instances, major_versions=None):
        self._clusters = clusters
        self._instances = instances
        self._major_versions = major_versions or []

    def get_paginator(self, op):
        if op == "describe_db_clusters":
            return _FakePaginator([{"DBClusters": self._clusters}])
        if op == "describe_db_instances":
            return _FakePaginator([{"DBInstances": self._instances}])
        if op == "describe_db_major_engine_versions":
            return _FakePaginator([{"DBMajorEngineVersions": self._major_versions}])
        raise AssertionError(f"unexpected paginator {op}")


def test_iter_resources_normalizes_and_drops_tags():
    rds = _FakeRds(
        clusters=[{
            "Engine": "aurora-postgresql", "EngineVersion": "15.4",
            "DBClusterIdentifier": "cl1", "DBClusterArn": "arn:cl1", "MultiAZ": True,
            "TagList": [{"Key": "team", "Value": "data"}],
        }],
        instances=[{
            "Engine": "postgres", "EngineVersion": "12.4",
            "DBInstanceIdentifier": "in1", "DBInstanceArn": "arn:in1",
            "DBInstanceClass": "db.r5.large", "MultiAZ": False,
            "AutoMinorVersionUpgrade": True,
            "TagList": [{"Key": "env", "Value": "prod"}],
        }],
    )
    resources = list(index.iter_resources(rds))
    assert len(resources) == 2
    cluster = next(r for r in resources if r.resource_type == "cluster")
    instance = next(r for r in resources if r.resource_type == "instance")
    # Resource tags in the describe responses are not collected.
    assert not hasattr(cluster, "tags") and not hasattr(instance, "tags")
    assert instance.instance_class == "db.r5.large"
    assert cluster.instance_class is None
    # AutoMinorVersionUpgrade: read per instance for standalone instances. The
    # cluster here has no member instances, so its effective value is None.
    assert instance.auto_minor_version_upgrade is True
    assert cluster.auto_minor_version_upgrade is None


def test_iter_resources_yields_each_cluster_member_as_its_own_instance():
    """Every member of a cluster (provisioned or Serverless v2) is yielded as its
       own instance, carrying its own version and instance-level AMVU plus the
       parent cluster's ID and cluster-level AMVU. The cluster itself is not
       yielded when it has members."""
    rds = _FakeRds(
        clusters=[
            # Serverless v2 cluster with two members.
            {"Engine": "aurora-postgresql", "EngineVersion": "17.9",
             "DBClusterIdentifier": "sv2", "DBClusterArn": "arn:sv2",
             "AutoMinorVersionUpgrade": True,
             "ServerlessV2ScalingConfiguration": {"MinCapacity": 8.0, "MaxCapacity": 64.0}},
            # Provisioned cluster with two members.
            {"Engine": "aurora-postgresql", "EngineVersion": "13.23",
             "DBClusterIdentifier": "prov", "DBClusterArn": "arn:prov",
             "AutoMinorVersionUpgrade": True},
        ],
        instances=[
            {"Engine": "aurora-postgresql", "EngineVersion": "17.9",
             "DBInstanceIdentifier": "sv2-writer", "DBInstanceArn": "arn:sv2-writer",
             "DBClusterIdentifier": "sv2", "AutoMinorVersionUpgrade": True},
            {"Engine": "aurora-postgresql", "EngineVersion": "17.9",
             "DBInstanceIdentifier": "sv2-reader", "DBInstanceArn": "arn:sv2-reader",
             "DBClusterIdentifier": "sv2", "AutoMinorVersionUpgrade": False},
            {"Engine": "aurora-postgresql", "EngineVersion": "13.23",
             "DBInstanceIdentifier": "prov-writer", "DBInstanceArn": "arn:prov-writer",
             "DBClusterIdentifier": "prov", "AutoMinorVersionUpgrade": True},
            {"Engine": "aurora-postgresql", "EngineVersion": "13.22",
             "DBInstanceIdentifier": "prov-reader", "DBInstanceArn": "arn:prov-reader",
             "DBClusterIdentifier": "prov", "AutoMinorVersionUpgrade": True},
        ],
    )
    by_id = {r.resource_id: r for r in index.iter_resources(rds)}
    # Four instance rows, no cluster rows (both clusters have members).
    assert set(by_id) == {"sv2-writer", "sv2-reader", "prov-writer", "prov-reader"}
    assert all(r.resource_type == "instance" for r in by_id.values())
    # Each member is joined to its parent cluster.
    assert by_id["sv2-reader"].cluster_id == "sv2"
    assert by_id["prov-writer"].cluster_id == "prov"
    # Instance-level and cluster-level AMVU are both carried, so a member that
    # diverges from its cluster (sv2-reader: off vs cluster on) is visible.
    assert by_id["sv2-reader"].auto_minor_version_upgrade is False
    assert by_id["sv2-reader"].cluster_auto_minor_version_upgrade is True
    # Each member reports its own engine version.
    assert by_id["prov-reader"].engine_version == "13.22"
    assert by_id["prov-writer"].engine_version == "13.23"


def test_iter_resources_cluster_with_no_members_yields_cluster_row():
    """A cluster with no member instances (e.g. Serverless v2 with none
       provisioned) is still yielded once, as a cluster-level row with the
       cluster AMVU and no instance AMVU."""
    rds = _FakeRds(
        clusters=[{"Engine": "aurora-postgresql", "EngineVersion": "17.7",
                   "DBClusterIdentifier": "empty", "DBClusterArn": "arn:empty",
                   "AutoMinorVersionUpgrade": True,
                   "ServerlessV2ScalingConfiguration": {"MinCapacity": 0.0, "MaxCapacity": 16.0}}],
        instances=[],
    )
    resources = list(index.iter_resources(rds))
    assert len(resources) == 1
    row = resources[0]
    assert row.resource_type == "cluster"
    assert row.resource_id == "empty"
    assert row.auto_minor_version_upgrade is None
    assert row.cluster_auto_minor_version_upgrade is True


def test_iter_resources_standalone_instance_has_no_cluster():
    """A standalone instance has no parent cluster; its cluster fields are None."""
    rds = _FakeRds(
        clusters=[],
        instances=[{"Engine": "mysql", "EngineVersion": "8.0.36",
                    "DBInstanceIdentifier": "plain", "DBInstanceArn": "arn:plain",
                    "AutoMinorVersionUpgrade": False}],
    )
    (row,) = list(index.iter_resources(rds))
    assert row.resource_id == "plain"
    assert row.cluster_id is None
    assert row.auto_minor_version_upgrade is False
    assert row.cluster_auto_minor_version_upgrade is None


def test_iter_resources_records_the_resource_id_a_plan_is_tied_to():
    """Plans are tied to RDS's immutable resource ID of the database they're set
       on: the cluster's for members and cluster-only rows, the instance's for a
       standalone instance. A member of a cluster that wasn't returned gets ""."""
    rds = _FakeRds(
        clusters=[
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBClusterIdentifier": "c1",
             "DBClusterArn": "arn:c1", "DbClusterResourceId": "cluster-AAA"},
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBClusterIdentifier": "empty",
             "DBClusterArn": "arn:empty", "DbClusterResourceId": "cluster-EMPTY"},
        ],
        instances=[
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBInstanceIdentifier": "m1",
             "DBInstanceArn": "arn:m1", "DBClusterIdentifier": "c1", "DbiResourceId": "db-MEMBER"},
            {"Engine": "mysql", "EngineVersion": "8.0.36", "DBInstanceIdentifier": "solo",
             "DBInstanceArn": "arn:solo", "DbiResourceId": "db-SOLO"},
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBInstanceIdentifier": "orphan",
             "DBInstanceArn": "arn:orphan", "DBClusterIdentifier": "missing", "DbiResourceId": "db-X"},
        ],
    )
    uid = {r.resource_id: r.plan_resource_uid for r in index.iter_resources(rds)}
    assert uid == {"m1": "cluster-AAA", "solo": "db-SOLO", "orphan": "", "empty": "cluster-EMPTY"}
    from versionlib import parse_version
    solo = next(r for r in index.iter_resources(rds) if r.resource_id == "solo")
    rec = index.build_record("111111111111", "us-east-1", parse_version("mysql", "8.0.36"),
                             solo, {}, [], {})
    assert rec["PlanResourceUid"] == "db-SOLO"


def _rds_with_docdb_and_neptune():
    """An RDS client whose describe calls also return DocumentDB and Neptune
       resources, as the real APIs do: a cluster with a member and an empty
       cluster for each, next to one Aurora cluster member and one RDS instance."""
    return _FakeRds(
        clusters=[
            {"Engine": "docdb", "EngineVersion": "4.0.0",
             "DBClusterIdentifier": "doc", "DBClusterArn": "arn:doc"},
            {"Engine": "docdb", "EngineVersion": "5.0.0",
             "DBClusterIdentifier": "doc-empty", "DBClusterArn": "arn:doc-empty"},
            {"Engine": "neptune", "EngineVersion": "1.2.1.0",
             "DBClusterIdentifier": "nep", "DBClusterArn": "arn:nep"},
            {"Engine": "Neptune", "EngineVersion": "1.3.2.1",
             "DBClusterIdentifier": "nep-empty", "DBClusterArn": "arn:nep-empty"},
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4",
             "DBClusterIdentifier": "aur", "DBClusterArn": "arn:aur"},
        ],
        instances=[
            {"Engine": "docdb", "EngineVersion": "4.0.0", "DBInstanceIdentifier": "doc-1",
             "DBInstanceArn": "arn:doc-1", "DBClusterIdentifier": "doc"},
            {"Engine": "neptune", "EngineVersion": "1.2.1.0", "DBInstanceIdentifier": "nep-1",
             "DBInstanceArn": "arn:nep-1", "DBClusterIdentifier": "nep"},
            {"Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBInstanceIdentifier": "aur-1",
             "DBInstanceArn": "arn:aur-1", "DBClusterIdentifier": "aur"},
            {"Engine": "postgres", "EngineVersion": "16.3", "DBInstanceIdentifier": "pg-1",
             "DBInstanceArn": "arn:pg-1"},
        ],
    )


def test_iter_resources_skips_documentdb_and_neptune():
    """DescribeDBInstances/DescribeDBClusters also return DocumentDB and Neptune
       resources. Their instances aren't yielded, and their empty clusters don't
       get a cluster-only row. Matching ignores case."""
    resources = list(index.iter_resources(_rds_with_docdb_and_neptune()))
    assert {r.resource_id for r in resources} == {"aur-1", "pg-1"}
    assert {r.engine for r in resources} == {"aurora-postgresql", "postgres"}


def test_is_rds_engine():
    for engine in ("postgres", "mysql", "mariadb", "aurora-mysql", "aurora-postgresql",
                   "oracle-ee", "sqlserver-se", "db2-ae", "custom-oracle-ee", ""):
        assert index._is_rds_engine(engine), engine
    for engine in ("docdb", "DocDB", " neptune ", "neptune"):
        assert not index._is_rds_engine(engine), engine


def test_scan_skips_documentdb_and_neptune_and_cleans_up_their_old_rows():
    """Skipped resources aren't marked as seen, so rows an earlier scan stored
       for them are treated as stale and deleted, while RDS rows are kept."""
    rds = _rds_with_docdb_and_neptune()

    class _Session:
        def client(self, service, region_name=None, **_):
            assert service == "rds"
            return rds

    seen: set = set()
    records = index.scan_region(_Session(), "us-east-1", "222222222222", {}, {}, {}, seen)
    assert {r["ResourceName"] for r in records} == {"aur-1", "pg-1"}
    assert seen == {"arn:aur-1", "arn:pg-1"}
    existing = [{"AccountId": "222222222222", "ResourceId": arn, "Region": "us-east-1"}
                for arn in ("arn:aur-1", "arn:pg-1", "arn:doc-1", "arn:nep-1", "arn:doc-empty")]
    stale = index.find_stale_keys(existing, seen, failed_regions=set())
    assert {k["ResourceId"] for k in stale} == {"arn:doc-1", "arn:nep-1", "arn:doc-empty"}


def test_scanner_clients_use_adaptive_retries():
    """Every client the scanner creates in a target account (EC2 for regions,
       RDS for the engine catalog and for the resource scan) gets the shared
       adaptive retry config, so RDS throttling is retried with backoff."""
    rds = _FakeRds(clusters=[], instances=[])
    rds_get_paginator = rds.get_paginator

    def get_paginator(op):
        if op == "describe_db_engine_versions":
            return _FakePaginator([{"DBEngineVersions": []}])
        return rds_get_paginator(op)

    rds.get_paginator = get_paginator

    class _Ec2:
        def describe_regions(self, AllRegions=False):
            return {"Regions": [{"RegionName": "us-east-1"}]}

    class _Session:
        def __init__(self):
            self.calls = []

        def client(self, service, region_name=None, config=None):
            self.calls.append((service, config))
            return _Ec2() if service == "ec2" else rds

    session = _Session()
    index.list_enabled_regions(session, "us-east-1")
    index.load_lifecycle(session, "us-east-1")
    index.scan_region(session, "us-east-1", "222222222222", {}, {}, {}, set())
    assert [service for service, _ in session.calls] == ["ec2", "rds", "rds"]
    for service, config in session.calls:
        assert config is not None, service
        assert config.retries == {"max_attempts": 8, "mode": "adaptive"}, service


def test_deprecated_versions_get_upgrade_targets_but_never_count_as_available():
    """The catalog is read with IncludeAll, so a database on a version RDS no
       longer offers gets its real major target instead of "Err". Deprecated
       versions aren't newer builds or targets for the outdated checks."""
    from versionlib import latest_major_upgrade, latest_minor_upgrade, parse_version
    catalog = _FakePaginator([{"DBEngineVersions": [
        {"Engine": "postgres", "EngineVersion": "13.4", "Status": "deprecated",
         "ValidUpgradeTarget": [{"EngineVersion": "13.20", "IsMajorVersionUpgrade": False},
                                {"EngineVersion": "14.17", "IsMajorVersionUpgrade": True},
                                {"EngineVersion": "17.4", "IsMajorVersionUpgrade": True}]},
        {"Engine": "postgres", "EngineVersion": "13.5", "Status": "deprecated", "ValidUpgradeTarget": []},
        {"Engine": "postgres", "EngineVersion": "13.20", "Status": "available",
         "ValidUpgradeTarget": [{"EngineVersion": "17.4", "IsMajorVersionUpgrade": True}]},
        {"Engine": "postgres", "EngineVersion": "17.4", "ValidUpgradeTarget": []},
    ]}])
    rds = _FakeRds(clusters=[], instances=[])
    base_get_paginator = rds.get_paginator
    rds.get_paginator = lambda op: catalog if op == "describe_db_engine_versions" else base_get_paginator(op)

    class _Session:
        def client(self, service, region_name=None, config=None):
            return rds

    lifecycle, available, targets = index.load_lifecycle(_Session(), "us-east-1")
    assert catalog.kwargs == {"IncludeAll": True}
    # A missing Status is treated as available, as before.
    assert sorted(v.raw for v in available["postgres"]) == ["13.20", "17.4"]
    assert ("postgres", 13, 4) not in lifecycle
    old = parse_version("postgres", "13.4")
    assert latest_major_upgrade("postgres", old, targets, available["postgres"]) == "17.4"
    assert latest_minor_upgrade("postgres", old, targets, available["postgres"]) == "13.20"
    # A deprecated version RDS lists with no targets stays unknown ("Err"), not "none offered".
    assert ("postgres", "13.5") not in targets
    assert latest_major_upgrade("postgres", parse_version("postgres", "13.5"), targets,
                                available["postgres"]) == "Err"


def test_find_stale_keys_removes_rows_for_resources_no_longer_present():
    """A row whose ARN wasn't seen this scan is stale and gets deleted."""
    existing = [
        {"AccountId": "1", "ResourceId": "arn:live", "Region": "us-east-1"},
        {"AccountId": "1", "ResourceId": "arn:deleted", "Region": "us-east-1"},
    ]
    stale = index.find_stale_keys(existing, {"arn:live"}, set())
    assert stale == [{"AccountId": "1", "ResourceId": "arn:deleted"}]


def test_find_stale_keys_keeps_rows_in_failed_regions():
    """If a region's scan failed, its rows are kept even though they weren't
       seen, so a transient error can't delete records for live databases."""
    existing = [
        {"AccountId": "1", "ResourceId": "arn:east", "Region": "us-east-1"},
        {"AccountId": "1", "ResourceId": "arn:west", "Region": "us-west-2"},
    ]
    stale = index.find_stale_keys(existing, set(), {"us-west-2"})
    assert stale == [{"AccountId": "1", "ResourceId": "arn:east"}]


def test_scan_region_records_seen_arns_even_when_version_unparseable():
    """Every resource found counts as seen, including one with an unparseable
       version, so cleanup never removes a resource that still exists."""
    rds = _FakeRds(
        clusters=[],
        instances=[
            {"Engine": "postgres", "EngineVersion": "16.11",
             "DBInstanceIdentifier": "good", "DBInstanceArn": "arn:good"},
            {"Engine": "postgres", "EngineVersion": "not-a-version",
             "DBInstanceIdentifier": "odd", "DBInstanceArn": "arn:odd"},
        ],
    )

    class _Session:
        def client(self, *_a, **_k):
            return rds

    seen = set()
    records = index.scan_region(_Session(), "us-east-1", "1", {}, {}, {}, seen)
    assert seen == {"arn:good", "arn:odd"}
    assert [r["ResourceId"] for r in records] == ["arn:good"]


def test_build_record_writes_instance_and_cluster_amvu_and_cluster_id():
    """The compliance record carries ClusterId and both AMVU levels as strings."""
    from versionlib import parse_version
    ev = parse_version("aurora-postgresql", "17.9")
    member = index.RdsResource(
        resource_type="instance", engine="aurora-postgresql", engine_version="17.9",
        resource_id="sv2-reader", arn="arn:sv2-reader", instance_class=None,
        multi_az=False, auto_minor_version_upgrade=False,
        cluster_id="sv2", cluster_auto_minor_version_upgrade=True,
    )
    rec = index.build_record("111111111111", "us-east-1", ev, member, {}, [], {})
    assert rec["ClusterId"] == "sv2"
    assert rec["InstanceAutoMinorVersionUpgrade"] == "false"
    assert rec["ClusterAutoMinorVersionUpgrade"] == "true"
    standalone = index.RdsResource(
        resource_type="instance", engine="aurora-postgresql", engine_version="17.9",
        resource_id="plain", arn="arn:plain", instance_class=None,
        multi_az=False, auto_minor_version_upgrade=True,
    )
    rec2 = index.build_record("111111111111", "us-east-1", ev, standalone, {}, [], {})
    assert rec2["ClusterId"] == ""
    assert rec2["ClusterAutoMinorVersionUpgrade"] == ""


def test_build_record_uses_valid_upgrade_targets():
    from versionlib import parse_version
    res = index.RdsResource(
        resource_type="instance", engine="postgres", engine_version="16.11",
        resource_id="db1", arn="arn:db1", instance_class="db.t3.micro",
        multi_az=False, auto_minor_version_upgrade=True,
    )
    ev = parse_version("postgres", "16.11")
    available = [parse_version("postgres", f"16.{m}") for m in range(9, 16)]
    upgrade_targets = {
        ("postgres", "16.11"): [
            ("16.15", False), ("17.9", True), ("18.6", True),
        ]
    }
    rec = index.build_record("222222222222", "us-east-1", ev, res, {}, available, upgrade_targets)
    # ResourceId (sort key) is the unique ARN; ResourceName is the friendly name.
    assert rec["ResourceId"] == "arn:db1"
    assert rec["ResourceName"] == "db1"
    assert rec["ResourceARN"] == "arn:db1"
    # Tags are never stored.
    assert "Tags" not in rec
    assert rec["LatestMinorUpgrade"] == "16.15"
    assert rec["LatestMajorUpgrade"] == "18.6"


def test_build_record_uses_arn_as_unique_key_for_same_named_resources():
    # An instance and a cluster both named "database-1" must produce DISTINCT
    # ResourceId sort keys (the collision bug that dropped records).
    from versionlib import parse_version
    ev = parse_version("postgres", "16.11")
    inst = index.RdsResource(
        resource_type="instance", engine="postgres", engine_version="16.11",
        resource_id="database-1", arn="arn:aws:rds:us-east-1:111111111111:db:database-1",
        instance_class="db.t3.micro", multi_az=False, auto_minor_version_upgrade=True,
    )
    clus = index.RdsResource(
        resource_type="cluster", engine="aurora-postgresql", engine_version="16.11",
        resource_id="database-1", arn="arn:aws:rds:us-east-1:111111111111:cluster:database-1",
        instance_class=None, multi_az=True, auto_minor_version_upgrade=None,
    )
    r1 = index.build_record("111111111111", "us-east-1", ev, inst, {}, [], {})
    r2 = index.build_record("111111111111", "us-east-1", ev, clus, {}, [], {})
    assert r1["ResourceId"] != r2["ResourceId"]     # unique keys -> no overwrite
    assert r1["ResourceName"] == r2["ResourceName"] == "database-1"  # same display name


# --- Extended support: authoritative DescribeDBMajorEngineVersions wiring ---

def test_major_int_maps_leading_component():
    # PostgreSQL reports "11"; (Aurora) MySQL reports "8.0". versionlib parses
    # major as the leading integer in both cases.
    assert index._major_int("11") == 11
    assert index._major_int("8.0") == 8
    assert index._major_int("5.7") == 5
    assert index._major_int("") is None
    assert index._major_int(None) is None


def test_parse_lifecycle_date_handles_iso_and_datetime():
    from datetime import datetime, date
    # ISO string with Z.
    assert index._parse_lifecycle_date("2024-02-29T23:59:59.999000+00:00") == date(2024, 2, 29)
    assert index._parse_lifecycle_date("2027-03-31Z") == date(2027, 3, 31)
    # boto3 may materialize a datetime.
    assert index._parse_lifecycle_date(datetime(2030, 2, 28, 0, 0)) == date(2030, 2, 28)
    # Unparseable -> None (never aborts a scan).
    assert index._parse_lifecycle_date("not-a-date") is None
    assert index._parse_lifecycle_date(None) is None


def test_load_support_windows_reads_standard_and_extended():
    from datetime import date
    rds = _FakeRds(
        clusters=[], instances=[],
        major_versions=[
            {  # open-source engine WITH extended support (PG 11)
                "Engine": "aurora-postgresql", "MajorEngineVersion": "11",
                "SupportedEngineLifecycles": [
                    {"LifecycleSupportName": "open-source-rds-standard-support",
                     "LifecycleSupportStartDate": "2019-11-26T00:00:00+00:00",
                     "LifecycleSupportEndDate": "2024-02-29T23:59:59.999000+00:00"},
                    {"LifecycleSupportName": "open-source-rds-extended-support",
                     "LifecycleSupportStartDate": "2024-03-01T00:00:00+00:00",
                     "LifecycleSupportEndDate": "2027-03-31T23:59:59.999000+00:00"},
                ],
            },
            {  # aurora-mysql "8.0" -> major 8
                "Engine": "aurora-mysql", "MajorEngineVersion": "8.0",
                "SupportedEngineLifecycles": [
                    {"LifecycleSupportName": "open-source-rds-standard-support",
                     "LifecycleSupportEndDate": "2026-07-31T23:59:59.999000+00:00"},
                ],
            },
            {  # commercial engine -> no lifecycle block, contributes nothing
                "Engine": "sqlserver-ex", "MajorEngineVersion": "15.00",
            },
        ],
    )
    from versionlib import parse_version, major_track_key
    windows = index.load_support_windows(rds)
    # Windows are keyed by major_track_key (track-aware so MySQL 8.0 vs 8.4 don't
    # collide). PostgreSQL has no track discriminator -> (engine, major, None).
    pg_key = major_track_key("aurora-postgresql", parse_version("aurora-postgresql", "11"))
    assert windows[pg_key].standard_support_end == date(2024, 2, 29)
    assert windows[pg_key].extended_support_end == date(2027, 3, 31)
    # Aurora MySQL 8.0 track, standard only (no extended in this fixture).
    am_key = major_track_key("aurora-mysql", parse_version("aurora-mysql", "8.0"))
    assert windows[am_key].standard_support_end == date(2026, 7, 31)
    assert windows[am_key].extended_support_end is None
    # Commercial engine (SQL Server) has no lifecycle block -> contributes nothing.
    assert all(k[0] != "sqlserver-ex" for k in windows)


def _aurora_mysql_major_versions():
    """DescribeDBMajorEngineVersions entries for Aurora MySQL 8.0 and 8.4."""
    def entry(version, std_end, ext_end):
        return {"Engine": "aurora-mysql", "MajorEngineVersion": version,
                "SupportedEngineLifecycles": [
                    {"LifecycleSupportName": "open-source-rds-standard-support",
                     "LifecycleSupportEndDate": f"{std_end}T23:59:59.999000+00:00"},
                    {"LifecycleSupportName": "open-source-rds-extended-support",
                     "LifecycleSupportEndDate": f"{ext_end}T23:59:59.999000+00:00"}]}
    return [entry("8.0", "2028-04-30", "2031-04-30"), entry("8.4", "2032-04-30", "2035-04-30")]


def test_load_support_windows_keeps_aurora_mysql_8_0_and_8_4_apart():
    """Regression: 8.0 and 8.4 used to share one key, so whichever the API
       returned last overwrote the other. Both orders must keep both."""
    from datetime import date
    from versionlib import parse_version, major_track_key
    k80 = major_track_key("aurora-mysql", parse_version("aurora-mysql", "8.0"))
    k84 = major_track_key("aurora-mysql", parse_version("aurora-mysql", "8.4"))
    for order in (_aurora_mysql_major_versions(), list(reversed(_aurora_mysql_major_versions()))):
        windows = index.load_support_windows(_FakeRds([], [], major_versions=order))
        assert windows[k80].standard_support_end == date(2028, 4, 30)
        assert windows[k80].extended_support_end == date(2031, 4, 30)
        assert windows[k84].standard_support_end == date(2032, 4, 30)
        assert windows[k84].extended_support_end == date(2035, 4, 30)


def test_scan_gives_aurora_mysql_3_and_8_4_databases_their_own_support_dates():
    """End to end: an Aurora MySQL 3 (MySQL 8.0) database shows 8.0's dates and
       an Aurora MySQL 8.4 database shows 8.4's, in either API order."""
    for order in (_aurora_mysql_major_versions(), list(reversed(_aurora_mysql_major_versions()))):
        rds = _FakeRds(
            clusters=[],
            instances=[
                {"Engine": "aurora-mysql", "EngineVersion": "8.0.mysql_aurora.3.10.0",
                 "DBInstanceIdentifier": "am3", "DBInstanceArn": "arn:am3"},
                {"Engine": "aurora-mysql", "EngineVersion": "8.4.mysql_aurora.8.4.10",
                 "DBInstanceIdentifier": "am84", "DBInstanceArn": "arn:am84"},
            ],
            major_versions=order,
        )
        base_get_paginator = rds.get_paginator
        rds.get_paginator = lambda op: (_FakePaginator([{"DBEngineVersions": []}])
                                        if op == "describe_db_engine_versions"
                                        else base_get_paginator(op))

        class _Session:
            def client(self, service, region_name=None, config=None):
                return rds

        lifecycle, available, targets = index.load_lifecycle(_Session(), "us-east-1")
        records = index.scan_region(_Session(), "us-east-1", "222222222222",
                                    lifecycle, available, targets, set())
        dates = {r["ResourceName"]: (r["StandardSupportEndDate"], r["ExtendedSupportEndDate"])
                 for r in records}
        assert dates == {"am3": ("2028-04-30", "2031-04-30"),
                         "am84": ("2032-04-30", "2035-04-30")}


def test_build_record_populates_extended_support_fields():
    from versionlib import parse_version
    from versionlib.models import LifecycleEntry, LifecycleStatus
    from datetime import date
    # PG 11 lifecycle: standard ended 2024-02-29, extended ends 2027-03-31.
    lifecycle = {
        ("aurora-postgresql", 11, None): LifecycleEntry(
            "aurora-postgresql", 11, status=LifecycleStatus.AVAILABLE,
            standard_support_end=date(2024, 2, 29),
            extended_support_end=date(2027, 3, 31),
        )
    }
    res = index.RdsResource(
        resource_type="cluster", engine="aurora-postgresql", engine_version="11.9",
        resource_id="db1", arn="arn:db1", instance_class=None, multi_az=True,
        auto_minor_version_upgrade=None,
    )
    ev = parse_version("aurora-postgresql", "11.9")
    rec = index.build_record("222222222222", "us-east-1", ev, res, lifecycle, [], {})
    assert rec["StandardSupportEndDate"] == "2024-02-29"
    assert rec["ExtendedSupportEndDate"] == "2027-03-31"
    # The record does not itself know "today"; OnExtendedSupport is computed with
    # date.today() inside build_record. As of the current fleet date PG11 is in
    # the window (2024-02-29 < today <= 2027-03-31), so it must be "true".
    assert rec["OnExtendedSupport"] == "true"


def test_build_record_no_support_window_is_blank_and_false():
    # No lifecycle entry (e.g. commercial engine / unknown major) -> blanks + false.
    from versionlib import parse_version
    res = index.RdsResource(
        resource_type="instance", engine="sqlserver-ex", engine_version="15.00.4480.2.v1",
        resource_id="db1", arn="arn:db1", instance_class="db.t3.micro", multi_az=False,
        auto_minor_version_upgrade=False,
    )
    ev = parse_version("sqlserver-ex", "15.00.4480.2.v1")
    rec = index.build_record("222222222222", "us-east-1", ev, res, {}, [], {})
    assert rec["StandardSupportEndDate"] == ""
    assert rec["ExtendedSupportEndDate"] == ""
    assert rec["OnExtendedSupport"] == "false"


def test_summarize_counts_extended_support():
    records = [
        _record("false", "false", "false"),  # not on extended (no field)
    ]
    records[0]["OnExtendedSupport"] = "true"
    records.append(_record("false", "false", "false"))  # OnExtendedSupport absent -> not counted
    s = index.summarize("222222222222", records, [])
    assert s["extendedSupportCount"] == 1


def test_summarize_extended_by_engine_breakdown():
    r1 = _record("false", "false", "false", engine="aurora-postgresql")
    r1["OnExtendedSupport"] = "true"
    r2 = _record("false", "false", "false", engine="aurora-postgresql")
    r2["OnExtendedSupport"] = "true"
    r3 = _record("false", "false", "false", engine="aurora-mysql")
    r3["OnExtendedSupport"] = "true"
    r4 = _record("false", "false", "false", engine="sqlserver-ex")  # not on extended
    s = index.summarize("222222222222", [r1, r2, r3, r4], [])
    assert s["extendedByEngine"] == {"aurora-postgresql": 2, "aurora-mysql": 1}
    assert s["extendedSupportCount"] == 3


def test_stamp_email_subscribed_stores_true_false():
    recs = [{"AccountId": "1"}, {"AccountId": "1"}]
    index.stamp_email_subscribed(recs, True)
    assert [r["EmailSubscribed"] for r in recs] == ["true", "true"]
    for missing in (None, False, "true"):
        index.stamp_email_subscribed(recs, missing)
        assert recs[0]["EmailSubscribed"] == "false"


# --- Failed scans ------------------------------------------------------------

def test_every_region_failing_marks_the_scan_failed():
    errors = [{"region": "us-east-1", "error": "AccessDenied"},
              {"region": "us-west-2", "error": "AccessDenied"}]
    out = index.mark_scan_failed({"accountId": "222222222222", "total": 0},
                                 ["us-east-1", "us-west-2"], errors)
    assert out["scanFailed"] is True
    assert "All 2 region(s) failed" in out["error"]
    assert "AccessDenied" in out["error"]


def test_some_regions_failing_is_not_a_failed_scan():
    out = index.mark_scan_failed({"accountId": "222222222222", "total": 4},
                                 ["us-east-1", "us-west-2"],
                                 [{"region": "us-west-2", "error": "throttled"}])
    assert "scanFailed" not in out


def test_no_regions_is_not_a_failed_scan():
    assert "scanFailed" not in index.mark_scan_failed({"accountId": "1"}, [], [])


# --- Region discovery --------------------------------------------------------

import pytest  # noqa: E402

class _RegionSession:
    def __init__(self, fail=False):
        self.regions_asked = []
        self.fail = fail

    def client(self, service, region_name=None, config=None):
        assert service == "ec2"
        self.regions_asked.append(region_name)
        session = self

        class _Ec2:
            def describe_regions(self, AllRegions=False):
                if session.fail:
                    raise Exception("explicit deny in a service control policy")
                return {"Regions": [{"RegionName": "eu-west-1"}, {"RegionName": "eu-central-1"}]}
        return _Ec2()


def test_regions_are_listed_from_the_lambda_region_not_us_east_1(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    s = _RegionSession()
    assert index.list_enabled_regions(s) == ["eu-west-1", "eu-central-1"]
    assert s.regions_asked == ["eu-west-1"]


def test_region_lookup_failure_explains_the_cdk_json_workaround(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    with pytest.raises(RuntimeError, match="set regions for it in cdk.json"):
        index.list_enabled_regions(_RegionSession(fail=True))


# --- Permanent assume-role errors (not retried by Step Functions) ----------

def _client_error(code):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": f"{code} message"}}, "AssumeRole")


def test_access_denied_is_a_permanent_scan_error(monkeypatch):
    def _deny(*a, **k):
        raise _client_error("AccessDenied")
    monkeypatch.setattr(index, "assume_role_session", _deny)
    try:
        index.assume_target_role("222222222222", "RDSVersionMonitoringRole", None)
        raise AssertionError("expected PermanentScanError")
    except index.PermanentScanError as e:
        assert str(e) == "AccessDenied: AccessDenied message"
        # The class name is the error name Step Functions matches on.
        assert type(e).__name__ == "PermanentScanError"


def test_transient_sts_errors_are_not_reclassified(monkeypatch):
    def _throttle(*a, **k):
        raise _client_error("Throttling")
    monkeypatch.setattr(index, "assume_role_session", _throttle)
    from botocore.exceptions import ClientError
    try:
        index.assume_target_role("222222222222", "RDSVersionMonitoringRole", None)
        raise AssertionError("expected ClientError")
    except index.PermanentScanError:
        raise AssertionError("throttling must stay retryable")
    except ClientError as e:
        assert e.response["Error"]["Code"] == "Throttling"


def test_handler_raises_permanent_error_before_scanning(monkeypatch):
    def _deny(*a, **k):
        raise _client_error("AccessDenied")
    monkeypatch.setattr(index, "assume_role_session", _deny)
    monkeypatch.setattr(index, "write_records", lambda recs: (_ for _ in ()).throw(AssertionError("no writes")))
    try:
        index.handler({"accountId": "222222222222"}, None)
        raise AssertionError("expected PermanentScanError")
    except index.PermanentScanError:
        pass


# --- Summary written to the history table ---------------------------------

def _stub_scan(monkeypatch, written):
    monkeypatch.setattr(index, "assume_role_session", lambda *a, **k: object())
    monkeypatch.setattr(index, "configured_regions", lambda account_id: ["us-east-1"])
    monkeypatch.setattr(index, "load_lifecycle", lambda session, region: ({}, {}, {}))
    rec = _record("true", "false")
    rec["Region"] = "us-east-1"
    monkeypatch.setattr(index, "scan_region", lambda *a, **k: [rec])
    monkeypatch.setattr(index, "write_records", lambda recs: None)
    monkeypatch.setattr(index, "prune_stale_records", lambda *a: 0)
    monkeypatch.setattr(index, "write_history_item",
                        lambda summary, ts, ttl: written.append((summary, ts, ttl)))


def test_scanner_writes_its_summary_and_returns_a_small_result(monkeypatch):
    written = []
    _stub_scan(monkeypatch, written)
    out = index.handler({"accountId": "222222222222", "emailSubscribed": True,
                         "cycleTimestamp": "2026-10-13T00:00:00+00:00", "ttl": 99}, None)
    assert out == {"accountId": "222222222222", "scanFailed": False}
    [(summary, ts, ttl)] = written
    assert summary["eolCount"] == 1 and ts == "2026-10-13T00:00:00+00:00" and ttl == 99


def test_scanner_without_a_cycle_returns_the_full_summary(monkeypatch):
    written = []
    _stub_scan(monkeypatch, written)
    out = index.handler({"accountId": "222222222222"}, None)
    assert out["eolCount"] == 1 and written == []


def test_regions_come_from_accounts_json(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": [
        {"accountId": "222222222222", "regions": ["us-west-2"]}, {"accountId": "333333333333"}]}))
    assert index.configured_regions("222222222222", str(path)) == ["us-west-2"]
    assert index.configured_regions("333333333333", str(path)) is None
    assert index.configured_regions("444444444444", str(path)) is None
    assert index.configured_regions("222222222222", str(tmp_path / "missing.json")) is None


def test_role_and_external_id_come_from_the_environment(monkeypatch):
    calls = []
    monkeypatch.setenv("CROSS_ACCOUNT_ROLE_NAME", "MonitorRole")
    monkeypatch.setenv("EXTERNAL_ID", "abc")
    written = []
    _stub_scan(monkeypatch, written)
    monkeypatch.setattr(index, "assume_role_session", lambda *a: calls.append(a) or object())
    index.handler({"accountId": "222222222222",
                   "cycleTimestamp": "2026-10-13T00:00:00+00:00", "ttl": 99}, None)
    assert calls == [("222222222222", "MonitorRole", "abc")]


def test_event_cannot_choose_the_role_external_id_or_regions(monkeypatch):
    calls, regions_seen = [], []
    monkeypatch.setenv("CROSS_ACCOUNT_ROLE_NAME", "MonitorRole")
    monkeypatch.setenv("EXTERNAL_ID", "abc")
    written = []
    _stub_scan(monkeypatch, written)
    monkeypatch.setattr(index, "assume_role_session", lambda *a: calls.append(a) or object())
    monkeypatch.setattr(index, "scan_region",
                        lambda session, region, *a, **k: regions_seen.append(region) or [])
    index.handler({"accountId": "222222222222", "roleName": "Admin", "externalId": "x",
                   "regions": ["eu-west-1"], "cycleTimestamp": "ts", "ttl": 1}, None)
    assert calls == [("222222222222", "MonitorRole", "abc")]
    assert regions_seen == ["us-east-1"]


@pytest.mark.parametrize("bad", ["", "12345", "2222222222222", "22222222222a", "*", None])
def test_invalid_account_id_is_a_permanent_error_before_any_call(monkeypatch, bad):
    monkeypatch.setattr(index, "assume_role_session",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AssumeRole")))
    with pytest.raises(index.PermanentScanError):
        index.handler({"accountId": bad}, None)


def test_history_item_shapes():
    from common.history import build_account_history_item, summary_from_history_item
    ok = index.summarize("222222222222", [_record("true", "false")], [])
    item = build_account_history_item(ok, "ts", 99)
    assert item["EolCount"] == 1 and item["ttl"] == 99 and "ScanFailed" not in item
    assert summary_from_history_item(item, "222222222222") == ok
    bad = build_account_history_item({"accountId": "222222222222", "scanFailed": True,
                                      "error": "All 2 region(s) failed"}, "ts", 99)
    assert bad["ScanFailed"] is True and "Summary" not in bad
    assert summary_from_history_item(bad, "222222222222")["error"] == "All 2 region(s) failed"
