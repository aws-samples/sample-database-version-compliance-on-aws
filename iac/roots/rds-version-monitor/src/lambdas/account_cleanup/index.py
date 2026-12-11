"""
Date: October 13, 2026
Summary: Removed-account cleanup Lambda. Runs as the last step of each scan
    cycle, while the run lock is held. It compares the account IDs actually
    present in the compliance and planned-upgrades tables (actual state) with
    the accounts listed in cdk.json, via accounts.json (desired state), and
    deletes the rows of every account that's no longer listed. Comparing
    against what's in DynamoDB, rather than a remembered previous list, also
    cleans up accounts removed before this step existed.
    Safeguards: it deletes nothing if accounts.json is missing, unreadable or
    empty (fail closed), or if a single run would remove more than 5 accounts
    and more than CLEANUP_MAX_REMOVED_PERCENT of the accounts in DynamoDB (a
    cdk.json saved with half its accounts missing). It never touches the
    history table, whose rows expire through TTL.
Inputs: event (unused) + env vars (ACCOUNTS_FILE, COMPLIANCE_TABLE_NAME,
    ACK_TABLE_NAME, CLEANUP_MAX_REMOVED_PERCENT) + accounts.json.
Outputs: { removedAccounts, deletedRows, blocked, reason? }.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from common.aws_helpers import client
from common.logging_config import get_logger

log = get_logger("account_cleanup")

NAMESPACE = "RDS/VersionCompliance"
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/accounts.json")
COMPLIANCE_TABLE = os.environ.get("COMPLIANCE_TABLE_NAME", "")
ACK_TABLE = os.environ.get("ACK_TABLE_NAME", "")
MAX_REMOVED_PERCENT = int(os.environ.get("CLEANUP_MAX_REMOVED_PERCENT", "20"))
# Removing this many accounts or fewer is never blocked, so a small estate
# (for example, removing 1 of 2 accounts) can always clean up.
MASS_DELETION_FLOOR = 5
SCAN_SEGMENTS = 4
DELETE_WORKERS = 8
# The IAM policy only allows reading these key attributes (see account-cleanup.ts).
KEY_ATTRIBUTES = ("AccountId", "ResourceId")


class DesiredStateUnavailable(Exception):
    """accounts.json couldn't be used, so nothing is deleted."""


def load_desired_accounts(path: str = "") -> Set[str]:
    """
    Summary: The account IDs listed in cdk.json, from accounts.json.
    Args: path (defaults to ACCOUNTS_FILE).
    Returns: set of account IDs.
    Exceptions: DesiredStateUnavailable if the file is missing, unreadable,
        or lists no accounts.
    """
    try:
        with open(path or ACCOUNTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise DesiredStateUnavailable(f"accounts.json unreadable: {e}") from e
    ids = {str((a or {}).get("accountId", "")) for a in (data.get("accounts") or [])}
    ids.discard("")
    if not ids:
        raise DesiredStateUnavailable("accounts.json lists no accounts")
    return ids


def _key_projection() -> Dict[str, Any]:
    """Request parameters that read only the key attributes. Select is sent
    explicitly because the IAM policy requires it."""
    return {
        "Select": "SPECIFIC_ATTRIBUTES",
        "ProjectionExpression": "#a, #r",
        "ExpressionAttributeNames": {"#a": KEY_ATTRIBUTES[0], "#r": KEY_ATTRIBUTES[1]},
    }


def actual_accounts(table: Any) -> Set[str]:
    """
    Summary: The distinct AccountId values in a table, from a parallel Scan
        that reads only the key attributes. Internal rows (keys starting with
        "_") are skipped.
    Args: table - a boto3 Table.
    Returns: set of account IDs.
    """
    def segment(n: int) -> Set[str]:
        found: Set[str] = set()
        kwargs: Dict[str, Any] = {**_key_projection(), "Segment": n, "TotalSegments": SCAN_SEGMENTS}
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                account = str(item.get("AccountId", ""))
                if account and not account.startswith("_"):
                    found.add(account)
            if "LastEvaluatedKey" not in resp:
                return found
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    with ThreadPoolExecutor(max_workers=SCAN_SEGMENTS) as pool:
        return set().union(*pool.map(segment, range(SCAN_SEGMENTS)))


def account_keys(table: Any, account_id: str) -> List[Dict[str, str]]:
    """Every row key for one account, from a Query that reads only the keys."""
    keys: List[Dict[str, str]] = []
    kwargs: Dict[str, Any] = {
        **_key_projection(),
        "KeyConditionExpression": "#a = :a",
        "ExpressionAttributeValues": {":a": account_id},
    }
    while True:
        resp = table.query(**kwargs)
        keys.extend({"AccountId": i["AccountId"], "ResourceId": i["ResourceId"]}
                    for i in resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return keys
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def delete_keys(table: Any, keys: Iterable[Dict[str, str]]) -> int:
    """
    Summary: Delete rows one DeleteItem at a time, in parallel. (BatchWriteItem
        isn't used because IAM can't limit it to deletes.) Deleting a row
        that's already gone is a no-op, so a retried run finishes cleanly.
    Args: table, keys.
    Returns: number of rows deleted.
    """
    keys = list(keys)
    with ThreadPoolExecutor(max_workers=DELETE_WORKERS) as pool:
        list(pool.map(lambda k: table.delete_item(Key=k), keys))
    return len(keys)


def check_mass_deletion(removed: Set[str], present: Set[str],
                        max_percent: int = MAX_REMOVED_PERCENT) -> Optional[str]:
    """
    Summary: Stop the run from removing a large share of the estate at once.
        Blocked only when more than MASS_DELETION_FLOOR accounts AND more than
        max_percent of the accounts in DynamoDB would be removed.
    Args: removed, present (all accounts found in DynamoDB), max_percent.
    Returns: the reason it's blocked, or None if it may proceed.
    """
    if len(removed) <= MASS_DELETION_FLOOR or not present:
        return None
    share = 100.0 * len(removed) / len(present)
    if share > max_percent:
        return (f"{len(removed)} of {len(present)} accounts ({share:.0f}%) are no longer in cdk.json, "
                f"more than cleanupMaxRemovedPercent ({max_percent}%). Nothing was deleted. If this is "
                "intended, raise cleanupMaxRemovedPercent for one deploy.")
    return None


def publish_outcome(blocked: bool, failed: bool) -> None:
    """Publish CleanupBlocked and CleanupFailed for this run, for the
       CleanupIssue alarm (best-effort; a metric failure is only logged).
       Removed accounts are recorded in the log (event account_removed)."""
    try:
        client("cloudwatch").put_metric_data(Namespace=NAMESPACE, MetricData=[
            {"MetricName": "CleanupBlocked", "Value": 1.0 if blocked else 0.0, "Unit": "Count"},
            {"MetricName": "CleanupFailed", "Value": 1.0 if failed else 0.0, "Unit": "Count"},
        ])
    except Exception as e:
        log.warning(f"could not publish cleanup metrics: {e}")


def _tables() -> List[Tuple[str, Any]]:
    import boto3
    ddb = boto3.resource("dynamodb")
    return [(name, ddb.Table(name)) for name in (COMPLIANCE_TABLE, ACK_TABLE) if name]


def cleanup(desired: Set[str], tables: List[Tuple[str, Any]],
            max_percent: int = MAX_REMOVED_PERCENT) -> Dict[str, Any]:
    """
    Summary: Delete the rows of accounts that are in DynamoDB but not in
        cdk.json, after the mass-deletion check.
    Args: desired (account IDs from accounts.json), tables [(name, Table)],
        max_percent.
    Returns: { removedAccounts, deletedRows, blocked, reason? }.
    """
    present_by_table = {name: actual_accounts(t) for name, t in tables}
    present = set().union(*present_by_table.values()) if present_by_table else set()
    removed = present - desired
    if not removed:
        return {"removedAccounts": [], "deletedRows": 0, "blocked": False}
    reason = check_mass_deletion(removed, present, max_percent)
    if reason:
        log.error(f"cleanup blocked: {reason}")
        return {"removedAccounts": [], "deletedRows": 0, "blocked": True, "reason": reason}
    deleted = 0
    for account_id in sorted(removed):
        counts = {}
        for name, table in tables:
            if account_id in present_by_table[name]:
                counts[name] = delete_keys(table, account_keys(table, account_id))
                deleted += counts[name]
        log.info(json.dumps({"event": "account_removed", "accountId": account_id, "deletedRows": counts}))
    return {"removedAccounts": sorted(removed), "deletedRows": deleted, "blocked": False}


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Lambda entry point. Never fails the scan cycle: problems are
        logged and published as CleanupBlocked / CleanupFailed, which drive
        the CleanupIssue alarm.
    Args: event, context.
    Returns: the cleanup result (see cleanup), plus failed: bool.
    """
    try:
        desired = load_desired_accounts()
    except DesiredStateUnavailable as e:
        log.error(f"cleanup skipped, nothing deleted: {e}")
        publish_outcome(blocked=True, failed=False)
        return {"removedAccounts": [], "deletedRows": 0, "blocked": True, "reason": str(e), "failed": False}
    try:
        result = cleanup(desired, _tables())
    except Exception as e:  # a failed cleanup must not fail the scan
        log.error(f"cleanup failed: {e}", exc_info=True)
        publish_outcome(blocked=False, failed=True)
        return {"removedAccounts": [], "deletedRows": 0, "blocked": False, "failed": True, "reason": str(e)}
    publish_outcome(blocked=result["blocked"], failed=False)
    return {**result, "failed": False}
