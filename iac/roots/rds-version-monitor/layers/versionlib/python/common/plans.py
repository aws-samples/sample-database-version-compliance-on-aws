"""
Date: August 29, 2026
Summary: Shared logic for planned upgrades, used by the dashboard widget (to set
    and show plans) and the notification handler (to hold or resume emails).
    A plan is stored in the Ack table as a row keyed by AccountId + ResourceId,
    where ResourceId is the plan key: the parent cluster's ARN for cluster
    members (so one plan covers every instance in the cluster, which upgrades
    as a unit) or the instance's own ARN for a standalone instance. The planned
    date is also written to AckUntil. A plan holds a database's emails until
    that date, unless the database has already reached the plan's target
    version, or the plan was set on an earlier database with the same name
    (told apart by RDS's resource ID, saved with the plan as PlanResourceUid).
Inputs: compliance records and Ack table rows (dicts).
Outputs: plan keys, deadlines, plan states and validation messages.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Iterable, Optional, Tuple

# Plans further out than this are rejected; a plan should be a real date.
MAX_PLAN_DAYS = 730


def plan_key(record: Dict[str, Any]) -> str:
    """
    Summary: The Ack-table key for a record's plan. Cluster members share their
        cluster's ARN, built from the instance ARN's partition, region and
        account plus the ClusterId; standalone instances (and cluster-only rows,
        whose ResourceId already is the cluster ARN) use their own ResourceId.
    Args: record - a compliance record.
    Returns: the plan key (an ARN), or "" if the record has no ResourceId.
    """
    arn = str(record.get("ResourceId", ""))
    cluster = str(record.get("ClusterId", "") or "")
    parts = arn.split(":")
    if cluster and len(parts) >= 6 and parts[0] == "arn":
        return ":".join(parts[:5] + ["cluster", cluster])
    return arn


def needs_upgrade(record: Dict[str, Any]) -> bool:
    """True if the record is EOL or outdated on minor or major (anything a plan
       would address)."""
    return any(record.get(k) == "true"
               for k in ("IsEOL", "IsOutdatedMinor", "IsMajorOutdated"))


def _parse_date(value: Any) -> Optional[date]:
    """Parse a YYYY-MM-DD string (or ISO datetime prefix); None if invalid."""
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def plan_deadline(records: Iterable[Dict[str, Any]],
                  today: date) -> Tuple[Optional[date], str]:
    """
    Summary: The latest date a plan may use for these records, so a plan can't
        run past a support deadline. On extended support: the extended support
        end (after which RDS force-upgrades). Otherwise: the standard support
        end, if still in the future (after which Extended Support billing
        starts). Across several records (a cluster), the earliest deadline wins.
    Args: records - the records the plan covers; today.
    Returns: (deadline date or None, reason text).
    """
    best: Tuple[Optional[date], str] = (None, "")
    for r in records:
        if r.get("OnExtendedSupport") == "true":
            d = _parse_date(r.get("ExtendedSupportEndDate"))
            reason = "RDS Extended Support ends"
        else:
            d = _parse_date(r.get("StandardSupportEndDate"))
            reason = "standard support ends (Extended Support charges start)"
            if d is not None and d < today:
                d = None  # already past; nothing left to protect
        if d is not None and (best[0] is None or d < best[0]):
            best = (d, reason)
    return best


def validate_plan_date(value: Any, records: Iterable[Dict[str, Any]],
                       today: date) -> Tuple[Optional[date], str]:
    """
    Summary: Check a proposed planned upgrade date.
    Args: value - the submitted date string; records - the records it covers;
        today.
    Returns: (parsed date, "") when valid, or (None, error message).
    """
    d = _parse_date(value) if isinstance(value, str) and len(value.strip()) == 10 else None
    if d is None:
        return None, "Enter the planned upgrade date as YYYY-MM-DD."
    if d < today:
        return None, "The planned upgrade date can't be in the past."
    # The support deadline is the more meaningful limit, so it's checked first.
    deadline, reason = plan_deadline(records, today)
    if deadline is not None and d > deadline:
        return None, (f"The planned upgrade date must be on or before "
                      f"{deadline.isoformat()}, when {reason}.")
    if d > today + timedelta(days=MAX_PLAN_DAYS):
        return None, f"The planned upgrade date must be within {MAX_PLAN_DAYS} days."
    return d, ""


def plan_matches_database(record: Dict[str, Any], plan: Dict[str, Any]) -> bool:
    """
    Summary: True if a plan was set on this database rather than on an earlier
        one with the same name. Plans are keyed by ARN, which RDS builds from
        the name, so a database deleted and recreated under the same name has
        the same ARN. RDS's resource ID (DbClusterResourceId / DbiResourceId)
        doesn't carry over, so the ID saved with the plan must match the
        record's. A plan or record without an ID (saved, or scanned, before IDs
        were recorded) matches, so existing plans keep working.
    Args: record (compliance record), plan (its Ack row).
    Returns: bool.
    """
    saved = str(plan.get("PlanResourceUid") or "")
    current = str(record.get("PlanResourceUid") or "")
    return not saved or not current or saved == current


def target_reached(record: Dict[str, Any], plan: Dict[str, Any]) -> bool:
    """
    Summary: True if the database is already on (or past) the plan's target
        version, so the planned upgrade has happened. Versions are compared
        with the same engine-aware parser the scanner uses.
    Args: record (compliance record), plan (its Ack row).
    Returns: False when the plan has no target, or either version can't be
        parsed (the plan then holds emails until its date, as before).
    """
    target = str(plan.get("TargetVersion") or "")
    current = str(record.get("EngineVersion") or "")
    if not target or not current:
        return False
    from versionlib import parse_version
    engine = str(record.get("Engine") or "")
    try:
        return parse_version(engine, current) >= parse_version(engine, target)
    except ValueError:  # includes versionlib's UnparseableVersionError
        return False


def plan_state(record: Dict[str, Any], plan: Optional[Dict[str, Any]],
               today: date) -> str:
    """
    Summary: The plan status for a record, used by the dashboard widget (to
        show it) and the notification handler (only "planned" holds emails).
    Args: record, plan (the Ack row for its plan key, or None), today.
    Returns: "planned" (date today or later), "overdue" (date passed and the
        record still needs an upgrade), or "" when the plan doesn't apply:
        there's no plan, it was set on an earlier database with the same name
        (plan_matches_database), the database reached the plan's target
        version (target_reached), or the record no longer needs an upgrade.
        In the last two cases the plan is treated as done.
    """
    if (not plan or not needs_upgrade(record) or not plan_matches_database(record, plan)
            or target_reached(record, plan)):
        return ""
    d = _parse_date(plan.get("PlannedUpgradeDate") or plan.get("AckUntil"))
    if d is None:
        return ""
    return "planned" if d >= today else "overdue"
