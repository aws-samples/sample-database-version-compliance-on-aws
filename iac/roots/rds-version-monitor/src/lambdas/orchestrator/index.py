"""
Date: August 29, 2026
Summary: Orchestrator Lambda. At the start of the monitoring cycle it
    reads the accounts to scan from accounts.json. CDK generates
    that file from cdk.json's targetAccounts at synth and ships it in a Lambda
    layer, so cdk.json is the single source of truth for the scan list, the
    scanner's assume-role grants, the alarms, and the dashboard. Adding or
    removing an account takes a cdk.json edit and a redeploy. It also checks
    the alerts topics once for confirmed email subscriptions and marks each
    account emailSubscribed true/false for its scanner to store. Returns the
    Map input for the state machine.
    It first takes a run lock in the history table so two scans never overlap.
Inputs: event { executionId } + env vars (ACCOUNTS_FILE, TOPIC_ARNS,
    HISTORY_TABLE_NAME, RUN_TIMEOUT_SECONDS) + the accounts.json file.
Outputs: { skipped, targetAccounts: [{accountId, emailSubscribed}], cycleTimestamp,
    historyTtl }, or { skipped: true, reason } when another run holds the lock.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from common.aws_helpers import client
from common.logging_config import get_logger
from common.subscriptions import is_subscribed, subscribed_accounts

log = get_logger("orchestrator")

# Every alerts topic (one per 180 owners), comma-separated.
TOPIC_ARNS = [a for a in os.environ.get("TOPIC_ARNS", "").split(",") if a]
NAMESPACE = "RDS/VersionCompliance"
# Leftover-stack check: alarm stacks are named <prefix>-Alarms-<NNN>, and
# cdk.json needs EXPECTED_ALARM_STACKS of them.
STACK_PREFIX = os.environ.get("STACK_PREFIX", "")
EXPECTED_ALARM_STACKS = int(os.environ.get("EXPECTED_ALARM_STACKS", "0"))

# Layers are extracted under /opt, so the accounts layer's accounts.json lands
# at /opt/accounts.json. The env var lets tests point at a temporary file.
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/accounts.json")
HISTORY_TABLE = os.environ.get("HISTORY_TABLE_NAME", "")
HISTORY_TTL_DAYS = int(os.environ.get("HISTORY_TTL_DAYS", "365"))
# The state machine's timeout: a run lock expires after this, so a run that
# died without releasing it can't block scans for longer.
RUN_TIMEOUT_SECONDS = int(os.environ.get("RUN_TIMEOUT_SECONDS", "21600"))
# The history-table item that holds the run lock.
LOCK_KEY = {"AccountId": "_run_lock", "CycleTimestamp": "lock"}

_ACCOUNT_ID_RE = re.compile(r"^\d{12}$")


def lookup_subscribed_accounts() -> Set[str]:
    """
    Summary: The accounts with a confirmed email subscription on the alerts
        topic, computed once per scan. A failed lookup never fails the scan; it
        logs a warning and raises SubscriptionLookupFailed; the handler then
        records every account as not subscribed until the next successful
        scan, and reports the failure in the SetupCheck alarm.
    Returns: set of account IDs.
    """
    if not TOPIC_ARNS:
        return set()
    try:
        return subscribed_accounts(client("sns"), TOPIC_ARNS)
    except Exception:
        log.warning("email subscription lookup failed; recording all accounts as not subscribed",
                    exc_info=True)
        raise SubscriptionLookupFailed()


class SubscriptionLookupFailed(Exception):
    """The Email Subscribed lookup failed; the scan still runs."""


def leftover_alarm_stacks(cfn: Any = None) -> int:
    """
    Summary: Alarm stacks (<prefix>-Alarms-NNN) beyond what cdk.json needs.
        CDK doesn't delete stacks that drop out of the app, so after the
        account count shrinks, an old alarm stack can linger with alarms that
        no longer get data. Counted here and reported by the SetupCheck alarm.
    Args: cfn - a CloudFormation client (for tests).
    Returns: the number of extra alarm stacks (0 if the check isn't configured).
    """
    if not STACK_PREFIX:
        return 0
    cfn = cfn or client("cloudformation")
    pattern = re.compile(rf"^{re.escape(STACK_PREFIX)}-Alarms-(\d+)$")
    live = {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "IMPORT_COMPLETE",
            "IMPORT_ROLLBACK_COMPLETE", "CREATE_FAILED", "UPDATE_FAILED", "ROLLBACK_COMPLETE",
            "UPDATE_ROLLBACK_FAILED", "DELETE_FAILED"}
    extra = 0
    for page in cfn.get_paginator("list_stacks").paginate(StackStatusFilter=sorted(live)):
        for st in page.get("StackSummaries", []):
            m = pattern.match(st.get("StackName", ""))
            if m and int(m.group(1)) > EXPECTED_ALARM_STACKS:
                log.warning(f"leftover alarm stack {st['StackName']}: delete it with "
                            f"aws cloudformation delete-stack --stack-name {st['StackName']} "
                            f"--region {os.environ.get('AWS_REGION', '<REGION>')}")
                extra += 1
    return extra


def publish_setup_checks(leftover: int, lookup_failed: bool) -> None:
    """Publish LeftoverStacks and SubscriptionLookupFailed (best-effort)."""
    try:
        client("cloudwatch").put_metric_data(Namespace=NAMESPACE, MetricData=[
            {"MetricName": "LeftoverStacks", "Value": float(leftover), "Unit": "Count"},
            {"MetricName": "SubscriptionLookupFailed", "Value": 1.0 if lookup_failed else 0.0, "Unit": "Count"},
        ])
    except Exception as e:
        log.warning(f"could not publish setup checks: {e}")


def parse_target_accounts(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Summary: Turn the accounts.json document into the scan list. Keeps the
        cdk.json order, drops duplicates (first one wins), and skips entries
        whose accountId isn't a 12-digit ID. A non-empty regions list is
        passed through so the scanner scans only those regions; otherwise the
        scanner scans every enabled region.
    Args: data - the parsed accounts.json document ({"accounts": [...]}).
    Inputs: data.
    Returns: list of {accountId, regions?} dicts.
    Functions: None.
    Exceptions: None.
    """
    seen: Set[str] = set()
    out: List[Dict[str, Any]] = []
    for entry in data.get("accounts", []) or []:
        account_id = str((entry or {}).get("accountId", ""))
        if not _ACCOUNT_ID_RE.match(account_id):
            log.warning(f"skipping invalid account id in accounts.json: {account_id!r}")
            continue
        if account_id in seen:
            continue
        seen.add(account_id)
        item: Dict[str, Any] = {"accountId": account_id}
        regions = entry.get("regions")
        if isinstance(regions, list) and regions:
            item["regions"] = [str(r) for r in regions]
        out.append(item)
    return out


def load_target_accounts(path: str = "") -> List[Dict[str, Any]]:
    """
    Summary: Read and parse the bundled accounts.json. A missing or unreadable
        file raises, so the cycle fails rather than scanning nothing (fail-closed).
    Args: path - file to read; defaults to ACCOUNTS_FILE.
    Inputs: the accounts.json file.
    Returns: list of {accountId, regions?} dicts.
    Functions: parse_target_accounts.
    Exceptions: OSError / json.JSONDecodeError if the file is missing or invalid.
    """
    with open(path or ACCOUNTS_FILE, encoding="utf-8") as f:
        return parse_target_accounts(json.load(f))


def acquire_run_lock(execution_id: str, now: int, table: Any = None) -> Optional[Dict[str, Any]]:
    """
    Summary: Take the run lock with a conditional write, so only one scan runs
        at a time (a manual start while the scheduled run is going, or a run
        that outlasts the schedule). The lock is free if no item exists, if
        the holder's ExpiresAt has passed (a run that died without releasing
        it), or if this same execution already holds it (a retried step).
        ExpiresAt is the state machine timeout, so a lock can never outlive
        the run that took it. The state machine releases it at the end.
    Args: execution_id - the Step Functions execution ARN; now - epoch
        seconds; table - a boto3 Table (for tests).
    Returns: None if this run holds the lock, else the current holder's item.
    Exceptions: Propagates DynamoDB errors other than the condition failing.
    """
    from botocore.exceptions import ClientError
    if table is None:
        import boto3
        table = boto3.resource("dynamodb").Table(HISTORY_TABLE)
    expires = now + RUN_TIMEOUT_SECONDS
    try:
        table.put_item(
            Item={**LOCK_KEY, "ExecutionArn": execution_id,
                  "AcquiredAt": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                  "ExpiresAt": expires, "ttl": expires + 86400},
            ConditionExpression="attribute_not_exists(AccountId) OR ExpiresAt < :now OR ExecutionArn = :me",
            ExpressionAttributeValues={":now": now, ":me": execution_id},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
        return None
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return e.response.get("Item") or {"ExecutionArn": "another run"}


def _attr(value: Any) -> Any:
    """Unwrap a low-level DynamoDB attribute value ({"S": "x"}) if needed."""
    if isinstance(value, dict) and len(value) == 1:
        return next(iter(value.values()))
    return value


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Start a scan cycle: take the run lock, then produce the Distributed
        Map's item list from the accounts listed in cdk.json (via
        accounts.json). Each item carries only the account ID and its Email
        Subscribed status; the scanner reads its role name, ExternalId and
        regions from its own configuration, which keeps the list at about 50
        bytes per account. Fails closed if no accounts are listed.
    Args: event - { executionId } from the state machine; context.
    Inputs: env ACCOUNTS_FILE, TOPIC_ARNS, HISTORY_TABLE_NAME, RUN_TIMEOUT_SECONDS.
    Returns: { skipped: true, reason } if another run holds the lock, else
        { skipped: false, targetAccounts: [{accountId, emailSubscribed}],
          cycleTimestamp, historyTtl }.
    Functions: acquire_run_lock, load_target_accounts, lookup_subscribed_accounts.
    Exceptions: RuntimeError if no accounts resolved (fail-closed).
    """
    now = int(time.time())
    execution_id = str((event or {}).get("executionId") or "")
    if HISTORY_TABLE and execution_id:
        holder = acquire_run_lock(execution_id, now)
        if holder is not None:
            reason = (f"another scan ({_attr(holder.get('ExecutionArn'))}) is still running; "
                      f"its lock expires at epoch {_attr(holder.get('ExpiresAt'))}")
            log.warning(f"skipping this run: {reason}")
            return {"skipped": True, "reason": reason}

    accounts = load_target_accounts()
    if not accounts:
        raise RuntimeError("No target accounts found in accounts.json (cdk.json targetAccounts).")
    lookup_failed = False
    try:
        subscribed = lookup_subscribed_accounts()
    except SubscriptionLookupFailed:
        subscribed, lookup_failed = set(), True
    try:
        leftover = leftover_alarm_stacks()
    except Exception:
        log.warning("leftover alarm stack check failed", exc_info=True)
        leftover = 0
    publish_setup_checks(leftover, lookup_failed)
    targets = [
        # emailSubscribed is passed through the Map to this account's scanner,
        # which stores it on the account's compliance rows for the dashboard.
        {"accountId": a["accountId"], "emailSubscribed": is_subscribed(a["accountId"], subscribed)}
        for a in accounts
    ]
    log.info(f"resolved {len(targets)} target accounts")
    return {
        "skipped": False,
        "targetAccounts": targets,
        "cycleTimestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        # Expiry for this cycle's history items, which Step Functions can't
        # compute itself (it has no date arithmetic).
        "historyTtl": now + HISTORY_TTL_DAYS * 86400,
    }
