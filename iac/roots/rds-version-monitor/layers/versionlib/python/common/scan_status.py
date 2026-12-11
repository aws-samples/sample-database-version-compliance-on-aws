"""
Date: August 29, 2026
Summary: Shared helpers for failed account scans. A scan fails when the
    scanner can't run at all (for example AssumeRole is denied: the Step
    Functions catch records it) or when every region it tried failed (the
    scanner marks it). Both cases set scanFailed on the account summary. The
    metrics publisher, notification handler and dashboard widget use these
    helpers so a failed scan is reported instead of being published as zero
    findings.
Inputs: account summaries read from the history table.
    An account where only some regions failed isn't a failed scan; it's
    listed separately as partially scanned.
Outputs: failure messages, the failed-account list and the partially
    scanned list.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

# Key of the single history-table item that records the latest cycle's failed
# and partially scanned accounts, and the engines and regions seen. The metrics publisher writes it; the widget reads it with one GetItem.
STATUS_KEY = {"AccountId": "_scan_status", "CycleTimestamp": "latest"}

# Error text is shown in emails and on the dashboard, so keep it short.
MAX_ERROR_LEN = 300


def scan_error(summary: Dict[str, Any]) -> Optional[str]:
    """
    Summary: The failure message for an account summary, or None if the scan
        didn't fail. The Step Functions catch stores the Lambda error as
        {"Error": ..., "Cause": "<JSON with errorMessage>"}; the scanner stores
        a plain string.
    Args: summary - an AccountSummary (or the catch step's output).
    Returns: a short message, or None.
    """
    if not summary.get("scanFailed"):
        return None
    err = summary.get("error")
    message: Optional[str] = None
    if isinstance(err, dict):
        cause = err.get("Cause")
        if isinstance(cause, str):
            try:
                parsed = json.loads(cause)
                message = parsed.get("errorMessage") if isinstance(parsed, dict) else None
            except ValueError:
                message = cause
        message = message or err.get("Error")
    elif err:
        message = str(err)
    return (message or "Scan failed").strip()[:MAX_ERROR_LEN]


def failed_accounts(summaries: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """
    Summary: The accounts whose scan failed this cycle, in summary order.
    Args: summaries - all AccountSummary dicts for the cycle.
    Returns: list of {"accountId", "error"}.
    """
    out: List[Dict[str, str]] = []
    for s in summaries or []:
        if not isinstance(s, dict):
            continue
        err = scan_error(s)
        if err is not None:
            out.append({"accountId": str(s.get("accountId", "")), "error": err})
    return out


def partial_accounts(summaries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Summary: The accounts scanned successfully but with some regions failing
        (for example, an SCP denies RDS reads in one region). Those regions'
        rows are kept from their last successful scan, and their databases
        aren't in this cycle's counts, so the dashboard lists them.
    Args: summaries - all AccountSummary dicts for the cycle.
    Returns: list of {"accountId", "regions": [failed regions], "error":
        the first region's error, shortened}.
    """
    out: List[Dict[str, Any]] = []
    for s in summaries or []:
        if not isinstance(s, dict) or scan_error(s) is not None:
            continue
        errors = [e for e in (s.get("errors") or []) if isinstance(e, dict)]
        if not errors:
            continue
        out.append({
            "accountId": str(s.get("accountId", "")),
            "regions": sorted({str(e.get("region", "")) for e in errors if e.get("region")}),
            "error": str(errors[0].get("error") or "Region scan failed").strip()[:MAX_ERROR_LEN],
        })
    return out
