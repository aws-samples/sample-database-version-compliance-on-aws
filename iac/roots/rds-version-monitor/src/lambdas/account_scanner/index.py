"""
Date: August 29, 2026
Summary: Account Scanner Lambda. For one target account, assumes the
    read-only cross-account role, enumerates all enabled regions (or a configured
    subset), pages DescribeDBInstances + DescribeDBClusters, classifies each database's version with versionlib
    (EOL, outdated minor, outdated major, extended support, latest minor and
    major upgrade targets), writes detail records to DynamoDB, and builds a
    small AccountSummary. Per-region/API errors are captured and do
    not abort the account; throttling is retried via adaptive backoff.
    The engine-version lifecycle catalog is fetched once per invocation
    and reused across regions to avoid redundant DescribeDBEngineVersions calls.
    The summary is written to the history table for the metrics publisher.
Inputs: event { accountId, emailSubscribed, cycleTimestamp, ttl } + env vars
    (role name, ExternalId) + accounts.json (regions).
Outputs: { accountId, scanFailed } (the full AccountSummary is in DynamoDB).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone, date as date_type
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from common.aws_helpers import assume_role_session, client, home_region
from common.history import build_account_history_item
from common.logging_config import get_logger

from versionlib import (
    parse_version,
    is_eol,
    is_outdated_minor,
    is_major_outdated,
    latest_minor_upgrade,
    latest_major_upgrade,
    format_version,
)
from versionlib.models import EngineVersion, LifecycleEntry, LifecycleStatus, SupportWindow
from versionlib import on_extended_support, support_dates, major_track_key
from versionlib.parsing import UnparseableVersionError

COMPLIANCE_TABLE = os.environ.get("COMPLIANCE_TABLE_NAME", "")
HISTORY_TABLE = os.environ.get("HISTORY_TABLE_NAME", "")
# accounts.json from the accounts layer: each account's optional regions list.
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/accounts.json")
MINOR_THRESHOLD = int(os.environ.get("MINOR_VERSION_THRESHOLD", "0"))

log = get_logger("account_scanner")

# STS error codes that won't fix themselves on a retry: the role is missing,
# its trust doesn't match (ScannerRoleName / ExternalId), or the request is
# malformed. Retrying only delays the scan-failure email.
PERMANENT_ASSUME_ROLE_ERRORS = {
    "AccessDenied", "AccessDeniedException", "ValidationError", "RegionDisabledException",
}


ACCOUNT_ID_RE = re.compile(r"^\d{12}$")


class PermanentScanError(Exception):
    """
    Summary: The account can't be scanned until someone fixes its setup (for
        example, the cross-account role or its trust). Step Functions matches
        this error name and doesn't retry it, so the account fails fast and its
        owners get the scan-failure email.
    """


def assume_target_role(account_id: str, role_name: str,
                       external_id: Optional[str]):
    """
    Summary: Assume the account's read-only role, classifying setup errors as
        permanent so they aren't retried.
    Args: account_id, role_name, external_id.
    Returns: a boto3 Session for the target account.
    Exceptions: PermanentScanError for the codes in PERMANENT_ASSUME_ROLE_ERRORS;
        other errors propagate unchanged (Step Functions may retry them).
    """
    from botocore.exceptions import ClientError
    try:
        return assume_role_session(account_id, role_name, external_id)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in PERMANENT_ASSUME_ROLE_ERRORS:
            message = e.response.get("Error", {}).get("Message", str(e))
            raise PermanentScanError(f"{code}: {message}") from e
        raise


@dataclass
class RdsResource:
    """
    Summary: A normalized view of one scanned RDS/Aurora resource, so cluster and
        instance API responses can be processed by a single loop. Normally this is
        a DB INSTANCE (standalone, or a member of an Aurora / Multi-AZ DB cluster);
        it is a DB CLUSTER only when that cluster has no member instances.
    Attributes:
        resource_type: "instance", or "cluster" for a cluster with no members.
        engine, engine_version: engine id and version string.
        resource_id, arn: identifier and ARN.
        instance_class: instance size (None for clusters).
        multi_az: Multi-AZ flag.
        auto_minor_version_upgrade: the INSTANCE-level AutoMinorVersionUpgrade
            (None for a cluster-only row, which has no instance).
        cluster_id: the parent DB cluster identifier (None for standalone
            instances).
        cluster_auto_minor_version_upgrade: the parent CLUSTER-level
            AutoMinorVersionUpgrade (None for standalone instances).
        plan_resource_uid: RDS's immutable, Region-unique resource ID of the
            database a planned upgrade for this row is set on: the parent
            cluster's DbClusterResourceId for cluster members and cluster-only
            rows, the instance's DbiResourceId for standalone instances. Unlike
            the ARN (built from the name), it changes when a database is deleted
            and recreated with the same name. "" when RDS didn't return it.
    """

    resource_type: str
    engine: str
    engine_version: str
    resource_id: str
    arn: str
    instance_class: Optional[str]
    multi_az: bool
    auto_minor_version_upgrade: Optional[bool]
    cluster_id: Optional[str] = None
    cluster_auto_minor_version_upgrade: Optional[bool] = None
    plan_resource_uid: str = ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_enabled_regions(session, region: str = "") -> List[str]:
    """
    Summary: Return the target account's enabled regions (BR — all regions).
        DescribeRegions is called in the monitoring region (where this Lambda
        runs), not a fixed one: that region exists in every partition, and
        it's the region the customer deployed to, so it's the least likely to
        be blocked by an SCP. A failure raises a clear error, which the scan
        reports as a failed scan for the account.
    Args: session - the assumed session; region - override (defaults to the
        Lambda's own region).
    Returns: list of region names.
    Exceptions: RuntimeError if the regions can't be listed.
    """
    region = region or home_region() or "us-east-1"
    try:
        ec2 = client("ec2", region=region, session=session)
        resp = ec2.describe_regions(AllRegions=False)
    except Exception as e:
        raise RuntimeError(
            f"Couldn't list the account's enabled regions from {region}: {e}. If an "
            f"SCP blocks {region} in this account, set regions for it in cdk.json "
            "targetAccounts, which skips this lookup."
        ) from e
    return [r["RegionName"] for r in resp["Regions"]]


# RDS DescribeDBMajorEngineVersions lifecycle-support names (open-source engines).
_STANDARD_SUPPORT = "open-source-rds-standard-support"
_EXTENDED_SUPPORT = "open-source-rds-extended-support"


def _major_int(major_engine_version: str) -> Optional[int]:
    """
    Summary: Map an RDS MajorEngineVersion string to the integer `major` used as
        the LifecycleEntry key. RDS reports it as "11" for PostgreSQL and "8.0"
        for (Aurora) MySQL; versionlib's parser stores `major` as the leading
        integer in both cases (11, 8), so the leading component is the join key.
    Args: major_engine_version - the RDS MajorEngineVersion string.
    Returns: the integer major, or None if it cannot be parsed.
    """
    try:
        return int(str(major_engine_version).split(".")[0])
    except (TypeError, ValueError):
        return None


def _parse_lifecycle_date(value: Any) -> Optional["date_type"]:
    """
    Summary: Parse an RDS LifecycleSupport date (an ISO-8601 datetime string or a
        boto3-materialized datetime) into a plain date. Returns None on anything
        unparseable so a bad entry cannot abort the scan.
    Args: value - a datetime, an ISO string, or None.
    Returns: date or None.
    """
    if value is None:
        return None
    if hasattr(value, "date") and callable(getattr(value, "date")):
        # datetime -> date.
        try:
            return value.date()
        except Exception:
            return None
    try:
        # Handle trailing 'Z' and fractional seconds in ISO strings.
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text).date()
    except (TypeError, ValueError):
        return None


def load_support_windows(rds) -> Dict[Any, SupportWindow]:
    """
    Summary: Build a per-major-track SupportWindow map from RDS's authoritative
        DescribeDBMajorEngineVersions data. For open-source engines (MySQL,
        PostgreSQL and their Aurora variants) each major carries a
        SupportedEngineLifecycles array with a standard-support entry and, when
        eligible, an extended-support entry; commercial engines (SQL Server,
        Oracle, Db2) omit the array entirely, so they simply contribute nothing.
        This is the ONLY authoritative source for standard/extended support dates
        — DescribeDBEngineVersions does not return them.

        The MajorEngineVersion string is PARSED (not int-truncated) so its major
        track is captured correctly: MySQL "8.0" and "8.4" are different major
        tracks with different support windows, but both truncate to int 8 — so
        keying by a bare int would collide them and lose one window. The window is
        keyed by the parsed version's major-track key so it aligns with how the
        lifecycle lookup resolves a running version.
    Args: rds - a region-scoped boto3 RDS client.
    Returns: {major_track_key: SupportWindow}.
    Functions: parse_version, major_track_key, _parse_lifecycle_date.
    Exceptions: Propagates client errors to the caller (per-region isolated).
    """
    windows: Dict[Any, SupportWindow] = {}
    paginator = rds.get_paginator("describe_db_major_engine_versions")
    for page in paginator.paginate():
        for mev in page.get("DBMajorEngineVersions", []):
            engine = mev.get("Engine", "")
            mev_str = mev.get("MajorEngineVersion", "")
            if not engine or not mev_str:
                continue
            try:
                parsed = parse_version(engine, mev_str)
            except UnparseableVersionError:
                continue
            std_end: Optional[date_type] = None
            ext_end: Optional[date_type] = None
            for lc in mev.get("SupportedEngineLifecycles", []) or []:
                name = lc.get("LifecycleSupportName")
                end = _parse_lifecycle_date(lc.get("LifecycleSupportEndDate"))
                if name == _STANDARD_SUPPORT:
                    std_end = end
                elif name == _EXTENDED_SUPPORT:
                    ext_end = end
            if std_end is not None or ext_end is not None:
                windows[major_track_key(engine, parsed)] = SupportWindow(
                    standard_support_end=std_end, extended_support_end=ext_end
                )
    return windows


def load_lifecycle(session, region: str) -> Tuple[Dict, Dict[str, List[EngineVersion]], Dict]:
    """
    Summary: Build LifecycleData for a region from DescribeDBEngineVersions,
        then merge static overrides. Also returns available versions per
        engine (for outdated-minor detection) and the ValidUpgradeTarget map
        (for authoritative minor/major upgrade targets).
    Args: session, region.
    Returns: (lifecycle_data, available_by_engine, upgrade_targets).
    Functions: parse_version.
    Exceptions: Propagates client errors to the caller (per-region isolated).
    """
    rds = client("rds", region=region, session=session)
    lifecycle: Dict = {}
    available: Dict[str, List[EngineVersion]] = {}
    upgrade_targets: Dict = {}
    # Authoritative standard/extended support windows, per (engine, major), from
    # DescribeDBMajorEngineVersions (the only API that returns these dates).
    support_windows = load_support_windows(rds)
    paginator = rds.get_paginator("describe_db_engine_versions")
    # IncludeAll also returns versions that are no longer available to create
    # (Status "deprecated"), so a database still running one gets its real
    # upgrade targets instead of "Err". Only available versions count as
    # newer builds or upgrade targets for the outdated checks.
    for page in paginator.paginate(IncludeAll=True):
        for dev in page.get("DBEngineVersions", []):
            engine = dev.get("Engine", "")
            ver = dev.get("EngineVersion", "")
            try:
                ev = parse_version(engine, ver)
            except UnparseableVersionError:
                continue
            # Capture RDS's authoritative valid upgrade paths, keyed by the FULL
            # version string. (engine, major, minor) is NOT unique per catalog
            # entry — e.g. every aurora-mysql "8.0.mysql_aurora.3.xx.y" parses to
            # major=8/minor=0, so keying on that collides and only the last
            # entry's targets survive. The raw version string is unique.
            targets = [
                (t.get("EngineVersion", ""), bool(t.get("IsMajorVersionUpgrade")))
                for t in dev.get("ValidUpgradeTarget", [])
            ]
            if (dev.get("Status") or "available") != "available":
                # Not available to create: keep only its upgrade paths. An
                # empty list is skipped, so the target shows "Err" (unknown)
                # rather than "" (RDS offers none).
                if targets:
                    upgrade_targets[(engine, ver)] = targets
                continue
            available.setdefault(engine, []).append(ev)
            lifecycle[(engine, ev.major, ev.minor)] = LifecycleEntry(
                engine=engine, major=ev.major, minor=ev.minor,
                status=LifecycleStatus.AVAILABLE,
            )
            upgrade_targets[(engine, ver)] = targets
    # Write authoritative major-level lifecycle entries carrying the standard and
    # extended support windows. These are keyed (engine, major, None) — the
    # major-level fallback that support_dates()/is_eol()/on_extended_support()
    # look up. Extended support is a major-version concept in RDS, so it belongs
    # at the major level, not per minor.
    # support_windows is keyed by major_track_key(engine, parsed_major_version):
    # (engine, major, None) for postgres, (engine, major, ("track", disc)) for
    # MySQL/MariaDB, or (engine, major, ("mysql", minor)) for Aurora MySQL, which
    # is matched on its MySQL version. Store the LifecycleEntry at that same key so the
    # lookup (which also uses major_track_key) resolves it, keeping different major
    # tracks (e.g. MySQL 8.0 vs 8.4) from colliding onto one entry.
    for key, window in support_windows.items():
        engine = key[0]
        major = key[1]
        lifecycle[key] = LifecycleEntry(
            engine=engine, major=major, minor=None,
            status=LifecycleStatus.AVAILABLE,
            standard_support_end=window.standard_support_end,
            extended_support_end=window.extended_support_end,
        )
    return lifecycle, available, upgrade_targets



def _optional_bool(value: Any) -> Optional[bool]:
    """Return bool(value), or None when the API omitted the field."""
    return None if value is None else bool(value)


def _bool_str(value: Optional[bool]) -> str:
    """Serialize an optional bool as "true"/"false", or "" when unknown."""
    if value is None:
        return ""
    return "true" if value else "false"


def _plan_resource_uid(instance: Dict[str, Any], cluster_id: Optional[str],
                       parent: Optional[Dict[str, Any]]) -> str:
    """
    Summary: The immutable resource ID of the database an instance's planned
        upgrade is set on (see RdsResource.plan_resource_uid).
    Args: instance (a DescribeDBInstances entry), cluster_id (its cluster, or
        None), parent (that cluster's DescribeDBClusters entry, or None).
    Returns: the cluster's DbClusterResourceId for a cluster member, the
        instance's DbiResourceId for a standalone instance, or "" when the
        member's cluster wasn't returned or RDS omitted the ID.
    """
    if cluster_id:
        return str((parent or {}).get("DbClusterResourceId") or "")
    return str(instance.get("DbiResourceId") or "")


# DescribeDBInstances and DescribeDBClusters also return Amazon DocumentDB and
# Amazon Neptune resources. Those services use their own engines, version
# numbering and end-of-life dates, so this solution doesn't monitor them.
_NON_RDS_ENGINE_PREFIXES = ("docdb", "neptune")


def _is_rds_engine(engine: Any) -> bool:
    """Return False for DocumentDB and Neptune engines, True for every other engine."""
    return not str(engine or "").strip().lower().startswith(_NON_RDS_ENGINE_PREFIXES)


def iter_resources(rds) -> Iterator[RdsResource]:
    """
    Summary: Yield every scannable RDS/Aurora resource in a region as a
        normalized RdsResource. DocumentDB and Neptune resources, which the same
        APIs return, are skipped (see _NON_RDS_ENGINE_PREFIXES). Because they
        aren't yielded, scan_region never marks them as seen, so the stale-row
        cleanup removes any rows an earlier scan stored for them.
        This defines the system's UNIT OF COMPLIANCE (the
        thing counted as one "database" everywhere: table rows, metrics, alarms):
        the DB INSTANCE. See the "What counts as a 'database'" section of the
        top-level README for the full definition and its consequences.

        - Standalone instances are yielded as-is.
        - Members of a DB cluster (Aurora provisioned, Aurora Serverless v2, or a
          Multi-AZ DB cluster) are each yielded as their OWN instance, carrying
          their own engine version and instance-level AutoMinorVersionUpgrade plus
          the parent cluster's ID and cluster-level AutoMinorVersionUpgrade. Counting
          per instance reflects blast radius (every running node exposed to an EOL
          or outdated version) and per-instance cost, and it surfaces any member
          whose configuration diverges from the cluster.
        - A cluster with NO member instances is yielded once as a cluster-level
          row, so it stays visible rather than silently disappearing.

        Clusters are paged first so each member instance can be joined to its
        parent cluster. Resource tags aren't collected: nothing uses them, and
        they can hold personal or sensitive data from the target accounts.
    Args: rds - a region-scoped boto3 RDS client.
    Inputs: rds.
    Returns: Iterator[RdsResource].
    Functions: None.
    Exceptions: Propagates paginator/client errors to the caller.
    """
    # Clusters first, so member instances can be joined to their parent.
    clusters: Dict[str, dict] = {}
    for page in rds.get_paginator("describe_db_clusters").paginate():
        for c in page.get("DBClusters", []):
            cluster_id = c.get("DBClusterIdentifier", "")
            if cluster_id and _is_rds_engine(c.get("Engine")):
                clusters[cluster_id] = c

    # Every instance is its own compliance unit. Members of a known cluster also
    # carry the cluster's ID and cluster-level AutoMinorVersionUpgrade.
    clusters_with_members: set = set()
    for page in rds.get_paginator("describe_db_instances").paginate():
        for i in page.get("DBInstances", []):
            if not _is_rds_engine(i.get("Engine")):
                continue
            cluster_id = i.get("DBClusterIdentifier") or None
            parent = clusters.get(cluster_id) if cluster_id else None
            if parent is not None:
                clusters_with_members.add(cluster_id)
            yield RdsResource(
                resource_type="instance",
                engine=i.get("Engine", ""),
                # Each member reports its own EngineVersion; fall back to the
                # cluster's only if the instance omits it.
                engine_version=i.get("EngineVersion")
                or (parent.get("EngineVersion", "") if parent else ""),
                resource_id=i.get("DBInstanceIdentifier", ""),
                arn=i.get("DBInstanceArn", ""),
                instance_class=i.get("DBInstanceClass"),
                multi_az=bool(i.get("MultiAZ")),
                auto_minor_version_upgrade=_optional_bool(i.get("AutoMinorVersionUpgrade")),
                cluster_id=cluster_id,
                cluster_auto_minor_version_upgrade=(
                    _optional_bool(parent.get("AutoMinorVersionUpgrade")) if parent else None
                ),
                plan_resource_uid=_plan_resource_uid(i, cluster_id, parent),
            )

    # Clusters with no member instances: one cluster-level row so they stay
    # visible (there is no instance to report on).
    for cluster_id, c in clusters.items():
        if cluster_id in clusters_with_members:
            continue
        yield RdsResource(
            resource_type="cluster",
            engine=c.get("Engine", ""),
            engine_version=c.get("EngineVersion", ""),
            resource_id=cluster_id,
            arn=c.get("DBClusterArn", ""),
            instance_class=None,
            multi_az=bool(c.get("MultiAZ")),
            auto_minor_version_upgrade=None,
            cluster_id=cluster_id,
            cluster_auto_minor_version_upgrade=_optional_bool(c.get("AutoMinorVersionUpgrade")),
            plan_resource_uid=str(c.get("DbClusterResourceId") or ""),
        )


def build_record(account_id: str, region: str, ev: EngineVersion, res: RdsResource,
                 lifecycle: Dict, available: List[EngineVersion],
                 upgrade_targets: Dict) -> Dict[str, Any]:
    """
    Summary: Build a DynamoDB compliance record for one resource using versionlib.
        EOL/outdated flags still drive alarms/metrics. The latest minor target
        is the newest available build in the version's major track; the
        latest major target comes from RDS's ValidUpgradeTarget data
        (including versions that are no longer available to create), or "Err"
        when RDS lists nothing for the version.
    Args: account_id, region, ev (parsed version), res (RdsResource), lifecycle,
        available (available versions for res.engine), upgrade_targets.
    Returns: the compliance record dict.
    Functions: is_eol, is_outdated_minor, latest_minor_upgrade, latest_major_upgrade.
    """
    eol = is_eol(res.engine, ev, lifecycle)
    outdated = is_outdated_minor(res.engine, ev, available, threshold=MINOR_THRESHOLD)
    major_outdated = is_major_outdated(res.engine, ev, available)
    minor_up = latest_minor_upgrade(res.engine, ev, upgrade_targets, available)
    major_up = latest_major_upgrade(res.engine, ev, upgrade_targets, available)
    # Authoritative support window (from DescribeDBMajorEngineVersions). Only
    # open-source engines populate these; commercial engines get "" / false.
    window = support_dates(res.engine, ev, lifecycle)
    extended = on_extended_support(res.engine, ev, lifecycle)
    return {
        "AccountId": account_id,
        # Sort-key VALUE is the resource ARN, which is globally unique (it
        # encodes region + type + identifier). The bare identifier is not unique
        # within an account — instance vs cluster, or same name across regions,
        # would collide and drop records. Keeping the attribute named ResourceId
        # avoids a table key-schema change.
        "ResourceId": res.arn,
        # Bare identifier kept for display in the dashboard widget.
        "ResourceName": res.resource_id,
        "Engine": res.engine,
        "ResourceType": res.resource_type,
        "EngineVersion": ev.raw or format_version(ev),
        "MajorVersion": str(ev.major),
        "MinorVersion": str(ev.minor),
        "IsEOL": "true" if eol else "false",
        "IsOutdatedMinor": "true" if outdated else "false",
        "IsMajorOutdated": "true" if major_outdated else "false",
        # Authoritative upgrade targets from RDS ValidUpgradeTarget (empty if none).
        "LatestMinorUpgrade": minor_up,
        "LatestMajorUpgrade": major_up,
        # Authoritative support window from DescribeDBMajorEngineVersions. Dates
        # are ISO (YYYY-MM-DD) or "" when unknown / engine ineligible. A database
        # is "on extended support" when standard support has ended but extended
        # support has not (RDS auto-enrolls it in the interim, and bills for it).
        "StandardSupportEndDate": window.standard_support_end.isoformat() if window.standard_support_end else "",
        "ExtendedSupportEndDate": window.extended_support_end.isoformat() if window.extended_support_end else "",
        "OnExtendedSupport": "true" if extended else "false",
        "LastChecked": _now_iso(),
        "ResourceARN": res.arn,
        "Region": region,
        "InstanceClass": res.instance_class or "",
        "MultiAZ": res.multi_az,
        # Parent cluster (blank for standalone instances).
        "ClusterId": res.cluster_id or "",
        # AutoMinorVersionUpgrade at both levels, so a mismatch is visible:
        # instance-level (blank on a cluster-only row) and cluster-level (blank for
        # standalone instances). "true"/"false"/"".
        "InstanceAutoMinorVersionUpgrade": _bool_str(res.auto_minor_version_upgrade),
        "ClusterAutoMinorVersionUpgrade": _bool_str(res.cluster_auto_minor_version_upgrade),
        # RDS's immutable resource ID of the database a planned upgrade for this
        # row is set on (cluster for members, else the instance). A plan saved
        # with a different ID was set on an earlier database with the same name.
        "PlanResourceUid": res.plan_resource_uid,
    }


def scan_region(session, region: str, account_id: str,
                lifecycle: Dict, available: Dict[str, List[EngineVersion]],
                upgrade_targets: Dict, seen_arns: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """
    Summary: Scan one region's clusters + instances through a single processing
        loop and return compliance records. Lifecycle/available/upgrade_targets
        are passed in (fetched once per invocation) to avoid redundant
        DescribeDBEngineVersions calls.
    Args: session, region, account_id, lifecycle, available, upgrade_targets.
    Returns: list of compliance record dicts.
    Functions: iter_resources, parse_version, build_record.
    Exceptions: Propagates to handler for per-region isolation.
    """
    rds = client("rds", region=region, session=session)
    records: List[Dict[str, Any]] = []
    for res in iter_resources(rds):
        # Record every resource that exists, even one whose version can't be
        # parsed, so stale-row cleanup never deletes a live resource's record.
        if seen_arns is not None and res.arn:
            seen_arns.add(res.arn)
        try:
            ev = parse_version(res.engine, res.engine_version)
        except UnparseableVersionError:
            log.warning(f"unparseable {res.resource_type} version {res.engine} {res.engine_version}")
            continue
        records.append(build_record(
            account_id, region, ev, res, lifecycle, available.get(res.engine, []), upgrade_targets
        ))
    return records


def stamp_email_subscribed(records: List[Dict[str, Any]], subscribed: Any) -> None:
    """
    Summary: Store whether the account has a confirmed email subscription on
        every one of its records, as "true"/"false". The orchestrator computes
        this once per scan and passes it in the Map item; anything other than
        True (missing, or an older orchestrator) is stored as "false".
    Args: records, subscribed (the emailSubscribed value from the event).
    """
    value = "true" if subscribed is True else "false"
    for r in records:
        r["EmailSubscribed"] = value


def write_records(records: List[Dict[str, Any]]) -> None:
    """Batch-write detail records to the compliance table."""
    if not COMPLIANCE_TABLE or not records:
        return
    import boto3
    resource = boto3.resource("dynamodb")
    tbl = resource.Table(COMPLIANCE_TABLE)
    with tbl.batch_writer(overwrite_by_pkeys=["AccountId", "ResourceId"]) as batch:
        for r in records:
            batch.put_item(Item=r)


def find_stale_keys(existing: List[Dict[str, Any]], seen_arns: Set[str],
                    failed_regions: Set[str]) -> List[Dict[str, str]]:
    """
    Summary: Decide which existing compliance rows belong to resources that no
        longer exist. A row is stale when its ResourceId (the resource ARN) was
        not seen in this scan AND its Region was not a region whose scan failed.
        Rows in a failed region are kept, so a transient API error can never
        delete records for databases that still exist. Rows in a region that is
        no longer in scope (removed from config or disabled) are treated as stale.
    Args:
        existing: current rows for the account (need AccountId, ResourceId, Region).
        seen_arns: ARNs of every resource found in this scan.
        failed_regions: regions whose scan raised an error this cycle.
    Returns: list of {AccountId, ResourceId} keys to delete.
    Functions: None.
    Exceptions: None.
    """
    stale: List[Dict[str, str]] = []
    for item in existing:
        arn = item.get("ResourceId", "")
        if not arn or arn in seen_arns:
            continue
        if item.get("Region", "") in failed_regions:
            continue
        stale.append({"AccountId": item["AccountId"], "ResourceId": arn})
    return stale


def prune_stale_records(account_id: str, seen_arns: Set[str],
                        failed_regions: Set[str]) -> int:
    """
    Summary: Delete compliance rows for resources that no longer exist in the
        account (see find_stale_keys for the safety rules). Queries the account's
        rows by partition key, then batch-deletes the stale ones.
    Args: account_id, seen_arns, failed_regions.
    Returns: number of rows deleted.
    Functions: find_stale_keys.
    Exceptions: Propagates DynamoDB errors to the caller.
    """
    if not COMPLIANCE_TABLE:
        return 0
    import boto3
    from boto3.dynamodb.conditions import Key
    tbl = boto3.resource("dynamodb").Table(COMPLIANCE_TABLE)
    existing: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {
        "KeyConditionExpression": Key("AccountId").eq(account_id),
        "ProjectionExpression": "AccountId, ResourceId, #r",
        "ExpressionAttributeNames": {"#r": "Region"},  # Region is a reserved word
    }
    while True:
        resp = tbl.query(**kwargs)
        existing.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    stale = find_stale_keys(existing, seen_arns, failed_regions)
    if stale:
        with tbl.batch_writer() as batch:
            for key in stale:
                batch.delete_item(Key=key)
    return len(stale)


def summarize(account_id: str, records: List[Dict[str, Any]], errors: List[Dict]) -> Dict[str, Any]:
    """
    Summary: Produce a small AccountSummary (counts by status, engine and
        region), which handler() writes to the history table.
    Args: account_id, records, errors.
    Returns: AccountSummary dict.
    """
    total = len(records)

    def _bucket(r: Dict[str, Any]) -> str:
        """Mutually-exclusive status bucket (EOL wins), for the stacked graph."""
        if r["IsEOL"] == "true":
            return "eol"
        major = r.get("IsMajorOutdated") == "true"
        minor = r["IsOutdatedMinor"] == "true"
        if major and minor:
            return "minorAndMajor"
        if major:
            return "majorOnly"
        if minor:
            return "minorOnly"
        return "upToDate"

    buckets = {"eol": 0, "majorOnly": 0, "minorOnly": 0, "minorAndMajor": 0, "upToDate": 0}
    by_engine: Dict[str, int] = {}
    # Extended-support count broken out per engine (only open-source engines are
    # ever eligible, so this is naturally sparse). Feeds the per-engine
    # extended-support dashboard graph, via the metrics publisher's estate-wide
    # per-Engine totals.
    extended_by_engine: Dict[str, int] = {}
    for r in records:
        buckets[_bucket(r)] += 1
        by_engine[r["Engine"]] = by_engine.get(r["Engine"], 0) + 1
        if r.get("OnExtendedSupport") == "true":
            extended_by_engine[r["Engine"]] = extended_by_engine.get(r["Engine"], 0) + 1

    # Alarm-driving counts (raw, not bucketed): a DB counts toward every problem
    # category it is in, so the alarms are independent of the stacked-graph buckets.
    eol_count = sum(1 for r in records if r["IsEOL"] == "true")
    outdated_minor_count = sum(1 for r in records if r["IsOutdatedMinor"] == "true")
    outdated_major_count = sum(1 for r in records if r.get("IsMajorOutdated") == "true")
    extended_support_count = sum(1 for r in records if r.get("OnExtendedSupport") == "true")

    return {
        "accountId": account_id,
        "total": total,
        "eolCount": eol_count,
        "outdatedMinorCount": outdated_minor_count,
        "outdatedMajorCount": outdated_major_count,
        "extendedSupportCount": extended_support_count,
        # Mutually-exclusive buckets for the estate-wide stacked graph.
        "buckets": buckets,
        "byEngine": by_engine,
        "extendedByEngine": extended_by_engine,
        # Regions with at least one database instance, for the widget's Region dropdown.
        "regions": sorted({str(r.get("Region")) for r in records if r.get("Region")}),
        "errors": errors,
    }


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Lambda entry point. Scans one account across regions, writes detail
        to DynamoDB, returns AccountSummary. Fails closed but isolates per-region
        errors so one region cannot abort the account. The
        lifecycle catalog is loaded once (first successful region) and reused.
    Args: event, context.
    Inputs: event { accountId, emailSubscribed, cycleTimestamp, ttl }. The
        role name and ExternalId come from the environment, and the regions
        from accounts.json, never from the event.
    Returns: { accountId, scanFailed } after writing the summary to the
        history table; the full AccountSummary when there's no cycleTimestamp.
    Functions: assume_target_role, list_enabled_regions, load_lifecycle, scan_region, write_records, summarize.
    Exceptions: PermanentScanError when the account ID isn't 12 digits, or
        the role can't be assumed for a setup reason (not retried by Step
        Functions). Otherwise raises only on total failure so Step
        Functions can Catch and record it.
    """
    account_id = str(event.get("accountId", ""))
    if not ACCOUNT_ID_RE.match(account_id):
        raise PermanentScanError(f"invalid account ID {account_id[:20]!r}: must be 12 digits")
    # The role, ExternalId and regions come only from this function's own
    # configuration, never from the event, so whoever invokes the function
    # can't choose them.
    role_name = os.environ.get("CROSS_ACCOUNT_ROLE_NAME", "RDSVersionMonitoringRole")
    external_id = os.environ.get("EXTERNAL_ID") or None
    log.info(f"scanning account {account_id}")

    session = assume_target_role(account_id, role_name, external_id)
    regions = configured_regions(account_id) or list_enabled_regions(session)

    all_records: List[Dict[str, Any]] = []
    errors: List[Dict] = []
    lifecycle: Optional[Dict] = None
    available: Dict[str, List[EngineVersion]] = {}
    upgrade_targets: Dict = {}
    seen_arns: Set[str] = set()
    failed_regions: Set[str] = set()

    for region in regions:
        try:
            # Fetch the engine-version catalog once, on the first region, and
            # reuse it across the account's regions (it is effectively the same
            # catalog everywhere). Avoids redundant DescribeDBEngineVersions.
            if lifecycle is None:
                lifecycle, available, upgrade_targets = load_lifecycle(session, region)
            recs = scan_region(session, region, account_id, lifecycle, available,
                               upgrade_targets, seen_arns)
            all_records.extend(recs)
        except Exception as e:  # per-region isolation
            log.warning(f"region {region} scan failed: {e}")
            errors.append({"region": region, "error": str(e)})
            failed_regions.add(region)

    stamp_email_subscribed(all_records, event.get("emailSubscribed"))
    write_records(all_records)
    # Remove rows for databases that no longer exist. Rows in a failed region
    # are kept, so a transient error can't delete live records.
    try:
        removed = prune_stale_records(account_id, seen_arns, failed_regions)
        if removed:
            log.info(f"removed {removed} stale records for account {account_id}")
    except Exception as e:  # cleanup must never fail the scan
        log.warning(f"stale-record cleanup failed for account {account_id}: {e}")
    summary = mark_scan_failed(summarize(account_id, all_records, errors), regions, errors)
    cycle_ts = event.get("cycleTimestamp")
    if not cycle_ts:
        # Invoked outside a scan cycle (for example, by hand): return the
        # full summary and write no history item.
        return summary
    write_history_item(summary, cycle_ts, int(event.get("ttl") or 0))
    return {"accountId": account_id, "scanFailed": bool(summary.get("scanFailed"))}


def configured_regions(account_id: str, path: str = "") -> Optional[List[str]]:
    """
    Summary: The regions cdk.json lists for an account (via accounts.json), or
        None to scan every enabled region. A missing or unreadable file also
        returns None, which scans every enabled region rather than none.
    Args: account_id, path (defaults to ACCOUNTS_FILE).
    Returns: list of region names, or None.
    """
    import json
    try:
        with open(path or ACCOUNTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        log.warning("accounts.json not readable; scanning all enabled regions")
        return None
    for entry in data.get("accounts", []) or []:
        if str((entry or {}).get("accountId")) == account_id:
            regions = entry.get("regions")
            if isinstance(regions, list) and regions:
                return [str(r) for r in regions]
            return None
    return None


def write_history_item(summary: Dict[str, Any], cycle_ts: str, ttl: int) -> None:
    """
    Summary: Store this account's summary for the cycle in the history table,
        where the metrics publisher reads it. Writing it here, instead of
        returning it through Step Functions, keeps the state machine's payload
        small at any account count. A rerun of the same scan overwrites the
        same key, so retries are safe.
    Args: summary, cycle_ts, ttl (epoch seconds).
    Returns: None.
    Exceptions: Propagates DynamoDB errors so Step Functions retries the scan.
    """
    if not HISTORY_TABLE:
        return
    import boto3
    boto3.resource("dynamodb").Table(HISTORY_TABLE).put_item(
        Item=build_account_history_item(summary, cycle_ts, ttl))


def mark_scan_failed(summary: Dict[str, Any], regions: List[str],
                     errors: List[Dict]) -> Dict[str, Any]:
    """
    Summary: Mark the summary as a failed scan when every region it tried
        failed (for example, RDS Describe calls denied in all of them). Without
        this, an account that couldn't be read would report zero findings.
        Some regions failing is not a failed scan: the account's other regions
        are still reported, and the failed regions' rows are kept.
    Args: summary, regions (regions tried), errors (one per failed region).
    Returns: the summary, with scanFailed and error set if every region failed.
    """
    if regions and len(errors) >= len(regions):
        first = errors[0]
        summary["scanFailed"] = True
        summary["error"] = (f"All {len(regions)} region(s) failed. First error "
                            f"({first.get('region')}): {first.get('error')}")
    return summary
