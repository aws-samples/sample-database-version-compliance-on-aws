"""
Date: August 29, 2026
Summary: Metrics Publisher Lambda. Reads each account's summary for
    the cycle from the history table (each scanner wrote its own), publishes
    low-cardinality CloudWatch custom metrics (namespace RDS/VersionCompliance)
    and writes the cycle's scan-status item for the dashboard. Never emits
    per-database identifiers as dimensions.
    Only metrics something reads are published:
    - Per account (3 per account): EOL, outdated minor and outdated major
      counts, for the alarms and the per-account bar graphs. They carry
      AccountId + AccountGroup, so each bar graph needs one SEARCH per account
      group. The group comes from accounts.json (generated from cdk.json).
    - Estate totals, summed across every account in this cycle, with no
      AccountId (per-engine totals carry Engine only): the EOL / outdated /
      up-to-date / extended-support lines and the per-engine extended-support
      lines. The estate graphs read these directly, so they aren't limited by
      how many accounts there are.
Inputs: event { accounts: [{accountId}], cycleTimestamp } from the state
    machine + env vars + accounts.json.
Outputs: PublishResult dict (metricsPublished, accounts).
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from common.aws_helpers import client
from common.logging_config import get_logger
from common.history import history_key, summary_from_history_item
from common.scan_status import STATUS_KEY, failed_accounts, partial_accounts, scan_error

NAMESPACE = "RDS/VersionCompliance"
HISTORY_TABLE = os.environ.get("HISTORY_TABLE_NAME", "")

# Engines eligible for RDS Extended Support (comma-separated from config). The
# publisher emits a per-engine ExtendedSupportDatabaseInstanceCount of 0 for each of
# these even when none are on extended support, so the per-engine dashboard graph
# always renders a flat-zero line rather than "No data".
EXTENDED_SUPPORT_ENGINES = [
    e.strip() for e in os.environ.get("EXTENDED_SUPPORT_ENGINES", "").split(",") if e.strip()
]

log = get_logger("metrics_publisher")

# accounts.json from the accounts layer (layers are extracted under /opt).
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/accounts.json")

# Used only if an account isn't in accounts.json. That shouldn't happen, since
# the scan list comes from the same file, but its metrics are still published.
UNGROUPED = "Ungrouped"


def load_account_groups(path: str = "") -> Dict[str, str]:
    """
    Summary: Read each account's dashboard group from accounts.json. A missing
        or unreadable file logs a warning and returns {}, so metrics are still
        published (under UNGROUPED) rather than lost.
    Args: path - file to read; defaults to ACCOUNTS_FILE.
    Returns: dict of accountId -> group ID (e.g. "Group001").
    """
    try:
        with open(path or ACCOUNTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        log.warning("accounts.json not readable; publishing per-account metrics as Ungrouped",
                    exc_info=True)
        return {}
    return {str(a["accountId"]): str(a["group"])
            for a in data.get("accounts", []) if a.get("accountId") and a.get("group")}


def _datum(name: str, dims: List[Dict[str, str]], value: Any) -> Dict[str, Any]:
    return {"MetricName": name, "Dimensions": dims, "Value": float(value or 0), "Unit": "Count"}


def build_metric_data(summary: Dict[str, Any],
                      group: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Summary: Build the per-account metrics for one account summary: only the
        three counts the alarms and per-account bar graphs read. Every other
        figure is published as an estate total (see build_estate_metric_data),
        so the custom-metric count is 3 per account. Dimensions are
        AccountId + AccountGroup (low cardinality).
    Args: summary - an AccountSummary dict; group - the account's dashboard
        group ID (UNGROUPED if not given).
    Returns: list of MetricDatum dicts.
    """
    # AccountGroup lets a bar graph show one group with a single SEARCH. Each
    # count is independent.
    grouped_dim = [{"Name": "AccountId", "Value": summary["accountId"]},
                   {"Name": "AccountGroup", "Value": group or UNGROUPED}]
    data: List[Dict[str, Any]] = [
        _datum("EOLDatabaseInstanceCount", grouped_dim, summary.get("eolCount", 0)),
        _datum("OutdatedMinorVersionCount", grouped_dim, summary.get("outdatedMinorCount", 0)),
        _datum("OutdatedMajorVersionCount", grouped_dim, summary.get("outdatedMajorCount", 0)),
    ]
    return data


def build_estate_metric_data(summaries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Summary: Build the estate-wide totals the two estate graphs read, by
        summing every account summary for this cycle. Totals have no AccountId;
        per-engine extended-support totals carry Engine only. Accounts whose
        scan failed are left out of the totals and counted in
        AccountsScanFailed instead, so the dashboard shows why the totals
        dropped. Every eligible engine is emitted (0 if none), so each
        per-engine line always renders.
    Args: summaries - all AccountSummary dicts for the cycle.
    Returns: list of MetricDatum dicts.
    """
    failed_count = sum(1 for s in summaries if scan_error(s) is not None)
    summaries = [s for s in summaries if scan_error(s) is None]
    # Metric name -> AccountSummary field, for the status-graph lines.
    fields = {"EOLDatabaseInstanceCount": "eolCount",
              "OutdatedMinorVersionCount": "outdatedMinorCount",
              "OutdatedMajorVersionCount": "outdatedMajorCount",
              "ExtendedSupportDatabaseInstanceCount": "extendedSupportCount"}
    totals = {name: 0.0 for name in fields}
    totals["StatusUpToDate"] = 0.0
    by_engine: Dict[str, float] = {e: 0 for e in EXTENDED_SUPPORT_ENGINES}
    for s in summaries:
        for name, field in fields.items():
            totals[name] += float(s.get(field, 0) or 0)
        totals["StatusUpToDate"] += float((s.get("buckets") or {}).get("upToDate", 0) or 0)
        for engine, count in (s.get("extendedByEngine") or {}).items():
            by_engine[engine] = by_engine.get(engine, 0) + float(count or 0)
    data = [_datum(name, [], value) for name, value in totals.items()]
    # One estate-wide count, not one metric per account: the failure alarm
    # needs only "did anything fail", and which accounts failed is recorded in
    # the history table and the notification email.
    data.append(_datum("AccountsScanFailed", [], failed_count))
    for engine in sorted(by_engine):
        data.append(_datum("ExtendedSupportDatabaseInstanceCount",
                           [{"Name": "Engine", "Value": engine}], by_engine[engine]))
    return data


def publish_metrics(summaries: List[Dict[str, Any]],
                    groups: Optional[Dict[str, str]] = None) -> int:
    """
    Summary: Publish per-account metrics and the estate totals in batches of 20
        (CloudWatch limit).
    Args: summaries - AccountSummary dicts; groups - accountId -> group ID
        (read from accounts.json if not given).
    Returns: number of datapoints published.
    """
    if groups is None:
        groups = load_account_groups()
    cw = client("cloudwatch")
    data: List[Dict[str, Any]] = []
    for summary in summaries:
        err = scan_error(summary)
        if err is not None:
            # No per-account counts for a failed scan. Publishing zeros would
            # clear the account's alarms and bars as if it were compliant; with
            # no datapoint, its alarms keep their last state (they treat
            # missing data as "ignore").
            log.warning(f"scan failed for account {summary['accountId']}: {err}; "
                        "skipping its per-account metrics")
            continue
        group = groups.get(summary["accountId"])
        if group is None:
            log.warning(f"account {summary['accountId']} not in accounts.json; "
                        f"publishing as {UNGROUPED}")
        data.extend(build_metric_data(summary, group))
    data.extend(build_estate_metric_data(summaries))
    for i in range(0, len(data), 20):
        cw.put_metric_data(Namespace=NAMESPACE, MetricData=data[i:i + 20])
    return len(data)


# The status item lists at most this many failed accounts in full, plus a
# total count, so it stays far below DynamoDB's 400 KB item limit even if every
# account fails (for example, a fleet-wide ExternalId mismatch).
MAX_STATUS_FAILED = 50
# BatchGetItem accepts at most 100 keys per call.
BATCH_GET_SIZE = 100
BATCH_GET_ATTEMPTS = 8


def build_history_items(summaries: List[Dict[str, Any]], cycle_ts: str) -> List[Dict[str, Any]]:
    """
    Summary: The history-table items to write for one cycle: the status item
        (STATUS_KEY) the dashboard widget reads with one GetItem. The
        per-account summaries are already there: each scanner writes its own.
        It lists failed accounts and partially scanned ones (some regions
        failed), each capped at MAX_STATUS_FAILED with a total count.
    Args: summaries, cycle_ts.
    Returns: list of items.
    """
    items: List[Dict[str, Any]] = []
    failed = failed_accounts(summaries)
    partial = partial_accounts(summaries)
    # Overwritten every cycle, so it has no TTL.
    # Engines and regions present this cycle, for the widget's dropdowns (it
    # reads only one account's rows when an Account filter is set).
    engines = sorted({e for s in summaries for e in (s.get("byEngine") or {})})
    regions = sorted({r for s in summaries for r in (s.get("regions") or [])})
    items.append({**STATUS_KEY, "LastCycle": cycle_ts,
                  "FailedAccounts": failed[:MAX_STATUS_FAILED],
                  "FailedAccountCount": len(failed),
                  "PartialAccounts": partial[:MAX_STATUS_FAILED],
                  "PartialAccountCount": len(partial),
                  "Engines": engines, "Regions": regions})
    return items


def write_history(summaries: List[Dict[str, Any]], cycle_ts: str) -> None:
    """Write the cycle's history items (see build_history_items)."""
    if not HISTORY_TABLE:
        return
    import boto3
    tbl = boto3.resource("dynamodb").Table(HISTORY_TABLE)
    with tbl.batch_writer() as batch:
        for item in build_history_items(summaries, cycle_ts):
            batch.put_item(Item=item)


def load_cycle_summaries(accounts: List[Dict[str, Any]], cycle_ts: str,
                         dynamodb: Any = None, sleep=time.sleep) -> List[Dict[str, Any]]:
    """
    Summary: Read every account's summary for this cycle from the history
        table. The account list is the one this run started with (passed from
        the state machine), not the deployed accounts.json, so a deploy
        partway through a scan can't change which accounts the run expects.
        Reads are strongly consistent, because each scanner wrote its item
        moments ago. An account with no item is reported as a failed scan.
    Args: accounts - [{accountId, ...}] from the run's discovery step;
        cycle_ts; dynamodb (a boto3 DynamoDB resource, for tests); sleep.
    Returns: one AccountSummary per account, in the given order.
    Exceptions: RuntimeError if DynamoDB keeps returning unprocessed keys
        after BATCH_GET_ATTEMPTS tries, so Step Functions retries the step.
    """
    ids: List[str] = []
    seen = set()
    for a in accounts or []:
        account_id = str((a or {}).get("accountId", ""))
        if account_id and account_id not in seen:
            seen.add(account_id)
            ids.append(account_id)
    if not HISTORY_TABLE or not ids:
        return [summary_from_history_item(None, i) for i in ids]
    if dynamodb is None:
        import boto3
        dynamodb = boto3.resource("dynamodb")
    found: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(ids), BATCH_GET_SIZE):
        pending = {HISTORY_TABLE: {"Keys": [history_key(i, cycle_ts) for i in ids[start:start + BATCH_GET_SIZE]],
                                   "ConsistentRead": True}}
        for attempt in range(BATCH_GET_ATTEMPTS):
            resp = dynamodb.batch_get_item(RequestItems=pending)
            for item in resp.get("Responses", {}).get(HISTORY_TABLE, []):
                found[str(item["AccountId"])] = item
            pending = resp.get("UnprocessedKeys") or {}
            if not pending:
                break
            sleep(min(0.05 * (2 ** attempt), 2.0))
        if pending:
            raise RuntimeError("DynamoDB left history keys unprocessed after "
                               f"{BATCH_GET_ATTEMPTS} attempts")
    missing = [i for i in ids if i not in found]
    if missing:
        log.warning(f"{len(missing)} account(s) recorded no scan result, first {missing[0]}")
    return [summary_from_history_item(found.get(i), i) for i in ids]


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Lambda entry point. Loads the cycle's account summaries, publishes
        metrics, writes the status item, then the heartbeat.
    Args: event, context.
    Inputs: event { accounts, cycleTimestamp } from the state machine.
    Returns: PublishResult dict, including the number of failed scans.
    Functions: load_cycle_summaries, publish_metrics,
        write_history, publish_cycle_completed.
    Exceptions: ValueError if the event has no accounts list; otherwise
        propagates on failure so Step Functions can retry/catch.
    """
    cycle_ts = event.get("cycleTimestamp") or datetime.now(timezone.utc).isoformat()
    accounts = (event or {}).get("accounts")
    if not isinstance(accounts, list):
        raise ValueError("expected { accounts: [...], cycleTimestamp } from the state machine")
    summaries = load_cycle_summaries(accounts, cycle_ts)
    log.info(f"publishing metrics for {len(summaries)} accounts")
    published = publish_metrics(summaries)
    write_history(summaries, cycle_ts)
    publish_cycle_completed()
    failed = failed_accounts(summaries)
    return {
        "metricsPublished": published,
        "accounts": len(summaries),
        "cycleTimestamp": cycle_ts,
        "failedScanCount": len(failed),
    }


def publish_cycle_completed() -> None:
    """
    Summary: Publish ScanCycleCompleted = 1 after a cycle's metrics and history
        are written. The ScanOverdue alarm treats a missing heartbeat as
        breaching, so a scan that stops running (schedule disabled, run failing
        before this step) turns the dashboard red instead of leaving it stale.
        Called last, so a failure earlier in the cycle sends no heartbeat.
    Returns: None.
    Exceptions: Propagates CloudWatch errors so Step Functions can retry.
    """
    client("cloudwatch").put_metric_data(Namespace=NAMESPACE, MetricData=[{
        "MetricName": "ScanCycleCompleted", "Value": 1.0, "Unit": "Count",
    }])
