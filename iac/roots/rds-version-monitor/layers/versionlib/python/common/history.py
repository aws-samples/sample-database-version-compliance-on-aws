"""
Date: October 13, 2026
Summary: The per-account, per-cycle history item, shared by the account
    scanner (which writes it at the end of its scan), the Step Functions catch
    path (which writes a failure item when the scanner crashes), and the metrics
    publisher (which reads every account's item for the cycle). Storing the
    summary in DynamoDB instead of passing it through Step Functions keeps the
    state machine's payload small at any account count.
Inputs: AccountSummary dicts, history-table items.
Outputs: history items, AccountSummary dicts.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from common.scan_status import scan_error

# Error text shown when an account in the cycle's list wrote no history item:
# the scanner and the catch path both failed to record anything.
NO_RESULT_ERROR = "No scan result recorded for this cycle"


def history_key(account_id: str, cycle_ts: str) -> Dict[str, str]:
    """The history-table key for one account in one cycle."""
    return {"AccountId": account_id, "CycleTimestamp": cycle_ts}


def build_account_history_item(summary: Dict[str, Any], cycle_ts: str, ttl: int) -> Dict[str, Any]:
    """
    Summary: The history item for one account's scan. A failed scan records
        ScanFailed and ScanError instead of counts. A successful scan keeps the
        same count attributes as before (for anyone reading the table) and adds
        the full summary as JSON, which the metrics publisher reads back.
    Args: summary - the scanner's AccountSummary; cycle_ts; ttl (epoch seconds).
    Returns: the item.
    """
    item: Dict[str, Any] = {**history_key(summary["accountId"], cycle_ts), "ttl": int(ttl)}
    err = scan_error(summary)
    if err is not None:
        item.update({"ScanFailed": True, "ScanError": err})
        return item
    item.update({
        "Total": int(summary.get("total", 0) or 0),
        "EolCount": int(summary.get("eolCount", 0) or 0),
        "OutdatedMinorCount": int(summary.get("outdatedMinorCount", 0) or 0),
        "OutdatedMajorCount": int(summary.get("outdatedMajorCount", 0) or 0),
        "ExtendedSupportCount": int(summary.get("extendedSupportCount", 0) or 0),
        "CompliancePct": str(summary.get("compliancePct", 100.0)),
        "Summary": json.dumps(summary, separators=(",", ":"), default=str),
    })
    return item


def summary_from_history_item(item: Optional[Dict[str, Any]], account_id: str) -> Dict[str, Any]:
    """
    Summary: Turn a cycle's history item back into an AccountSummary.
        - No item: a failed scan with NO_RESULT_ERROR, so the account is
          reported, never counted as clean.
        - Written by the scanner as a failure: ScanError is the message.
        - Written by the Step Functions catch: ScanErrorInfo holds the Lambda
          error object as JSON, returned as the {"Error", "Cause"} dict that
          scan_error knows how to read (it also shortens the text for emails
          and the dashboard).
        - A success: the stored Summary JSON.
    Args: item (or None), account_id.
    Returns: an AccountSummary dict.
    """
    if not item:
        return {"accountId": account_id, "scanFailed": True, "error": NO_RESULT_ERROR}
    if item.get("ScanFailed"):
        error: Any = item.get("ScanError") or "Scan failed"
        if "ScanErrorInfo" in item:
            # Written by the Step Functions catch: the Lambda error object
            # ({"Error", "Cause"}) as a JSON string.
            try:
                parsed = json.loads(item["ScanErrorInfo"])
                error = parsed if isinstance(parsed, dict) else str(parsed)
            except (TypeError, ValueError):
                error = str(item["ScanErrorInfo"])
        return {"accountId": account_id, "scanFailed": True, "error": error}
    try:
        summary = json.loads(item["Summary"])
    except (KeyError, TypeError, ValueError):
        return {"accountId": account_id, "scanFailed": True,
                "error": "Scan result for this cycle couldn't be read"}
    summary["accountId"] = account_id
    return summary
