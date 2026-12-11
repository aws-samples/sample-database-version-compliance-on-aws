"""
Date: August 29, 2026
Summary: CloudWatch custom widget Lambda. Renders the per-instance
    compliance detail table from DynamoDB for the DBA dashboard,
    with a filter bar above it. Custom widgets cannot run JavaScript, so the
    filter bar is a set of <select> controls plus Apply/Clear buttons wired with
    <cwdb-action action="call">: choosing Apply re-invokes this same Lambda,
    CloudWatch passes the selected values in widgetContext.forms.all, and the
    returned HTML (filtered table + filter bar with selections preserved)
    replaces the widget. Filtering and sorting happen server-side over the whole
    table, so results are never truncated before filtering. Results are paged
    (default 100 rows per page); Prev/Next buttons re-invoke the Lambda with the
    page number and the applied filters. Every input is
    validated, all output is HTML-escaped, and no secrets/PII are
    emitted.
Inputs: CloudWatch widget context event (filter-bar form values and
    button payloads), Lambda context (for this function's ARN), env var
    COMPLIANCE_TABLE_NAME.
Outputs: HTML string.
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from common.logging_config import get_logger
from common.plans import (
    needs_upgrade, plan_deadline, plan_key, plan_matches_database, plan_state,
    validate_plan_date,
)
from common.scan_status import STATUS_KEY

COMPLIANCE_TABLE = os.environ.get("COMPLIANCE_TABLE_NAME", "")
HISTORY_TABLE = os.environ.get("HISTORY_TABLE_NAME", "")
# accounts.json from the accounts layer, for the Account dropdown.
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/accounts.json")
# Failed accounts listed by name in the banner; the rest are counted.
MAX_FAILED_SHOWN = 10
ACK_TABLE = os.environ.get("ACK_TABLE_NAME", "")

# Plan action inputs are checked against these before anything is read/written.
ACCOUNT_RE = re.compile(r"^\d{12}$")
PLAN_KEY_RE = re.compile(r"^arn:aws[a-z-]*:rds:[a-z0-9-]+:\d{12}:(db|cluster):[A-Za-z0-9-]{1,63}$")
MAX_TICKET_LEN = 100
DEFAULT_PAGE_SIZE = 100
MAX_FILTER_LEN = 256
MAX_PAGE_NUMBER = 100000
# Leftover plans (see find_leftover_plans) listed below the table; the rest
# are counted, so the list can't grow the response without bound.
MAX_LEFTOVER_SHOWN = 50
# Safety ceiling for "All": keeps the widget's HTML under Lambda's 6 MB
# response limit (about 4.3 MB measured at 5,000 rows). If more rows match, the widget says so and suggests filtering.
MAX_ALL_ROWS = 5000

# Rows dropdown -> label. "all" turns paging off (the widget scrolls).
ROWS_OPTIONS = {
    "25": "25 per page",
    "50": "50 per page",
    "100": "100 per page",
    "all": "All",
}

# Status filter values -> label shown in the dropdown.
STATUS_OPTIONS = {
    "eol": "EOL",
    "extended": "On extended support",
    "major": "Outdated major",
    "minor": "Outdated minor",
    "minor_ok": "Up to date minor version",
    "major_ok": "Up to date major version",
    "uptodate": "Completely up to date",
    "planned": "Upgrade planned",
    "overdue": "Planned upgrade overdue",
    "unplanned": "Needs upgrade, no plan",
}

# Sort options -> label shown in the dropdown.
SORT_OPTIONS = {
    "default": "Account / cluster / resource",
    "extended": "Extended support end (soonest first)",
    "engine": "Engine / version",
}

# Text filters that are populated from the data. Maps the form field name to
# (record attribute, dropdown label).
TEXT_FILTERS = {
    "f_account": ("AccountId", "Account"),
    "f_engine": ("Engine", "Engine"),
    "f_region": ("Region", "Region"),
    "f_cluster": ("ClusterId", "Cluster"),
}

# Single auto minor version upgrade filter -> label shown in the dropdown.
# Combines the instance-level setting, the cluster-level setting and the
# mismatch check into one control.
AMVU_OPTIONS = {
    "inst_on": "Instance: on",
    "inst_off": "Instance: off",
    "clus_on": "Cluster: on",
    "clus_off": "Cluster: off",
    "both_on": "Instance and cluster on",
    "mismatch": "Mismatch (instance ≠ cluster)",
}

log = get_logger("widget")


def _clean_text(value: Any, name: str, max_len: int = MAX_FILTER_LEN) -> str:
    """
    Summary: Normalize an optional text filter value.
    Args: value - raw value; name - field name for the error; max_len - limit.
    Returns: the stripped string, or "" when absent.
    Exceptions: ValueError if the value is not a string or is too long.
    """
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > max_len:
        raise ValueError(f"invalid {name} filter")
    return value.strip()


def validate_params(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Summary: Validate and normalize the widget's inputs. Filter values come
        from the filter bar (widgetContext.forms.all) when CloudWatch submits
        them; otherwise from the "filters" object carried on the Prev/Next
        buttons, so paging keeps the applied filters either way. A reset request
        ignores both and returns to the defaults on page 1. The widget's
        stored params are ignored: the dashboard sets none.
    Args: event - the widget invocation event.
    Returns: dict with account, engine, region, cluster, status, amvu, sort,
        limit (page size), page and show_all.
    Exceptions: ValueError on malformed or out-of-range input.
    """
    ctx = event.get("widgetContext", {}) or {}
    forms = (ctx.get("forms", {}) or {}).get("all", {}) or {}
    carried = event.get("filters") or {}
    if not isinstance(forms, dict) or not isinstance(carried, dict):
        raise ValueError("invalid filters")
    reset = bool(event.get("reset"))
    forms = {} if reset else (forms or carried)

    page = 1 if reset else event.get("page", 1)
    try:
        page = max(1, min(int(page), MAX_PAGE_NUMBER))
    except (TypeError, ValueError):
        page = 1


    out: Dict[str, Any] = {
        "account": "",
        "engine": "",
        "region": "",
        "cluster": "",
        "status": "",
        "amvu": "",
        "sort": "default",
        "limit": DEFAULT_PAGE_SIZE,
        "page": page,
        "show_all": False,
    }

    # Filter-bar submissions override the defaults.
    for field, (_attr, _label) in TEXT_FILTERS.items():
        if field in forms:
            out[field[2:]] = _clean_text(forms.get(field), field)
    if "f_status" in forms:
        status = _clean_text(forms.get("f_status"), "f_status")
        if status and status not in STATUS_OPTIONS:
            raise ValueError("invalid status filter")
        out["status"] = status
    if "f_amvu" in forms:
        amvu = _clean_text(forms.get("f_amvu"), "f_amvu")
        if amvu and amvu not in AMVU_OPTIONS:
            raise ValueError("invalid auto-upgrade filter")
        out["amvu"] = amvu
    if "f_sort" in forms:
        sort = _clean_text(forms.get("f_sort"), "f_sort") or "default"
        if sort not in SORT_OPTIONS:
            raise ValueError("invalid sort")
        out["sort"] = sort
    if "f_rows" in forms:
        rows = _clean_text(forms.get("f_rows"), "f_rows")
        if rows and rows not in ROWS_OPTIONS:
            raise ValueError("invalid rows option")
        if rows == "all":
            out["show_all"] = True
        elif rows:
            out["limit"] = int(rows)
    return out


# Parallel Scan segments when no Account filter is set.
SCAN_SEGMENTS = 8
# Above this many distinct clusters, the Cluster dropdown lists only the
# selected account's clusters, so the filter bar stays usable at scale.
MAX_CLUSTER_OPTIONS = 200


def _paginate(call, **kwargs) -> List[Dict[str, Any]]:
    """Follow LastEvaluatedKey until a Query or Scan is exhausted."""
    items: List[Dict[str, Any]] = []
    while True:
        resp = call(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def query_all(account: str = "", table_factory=None) -> List[Dict[str, Any]]:
    """
    Summary: Read the compliance rows the page needs, so filtering is applied
        to the full data set rather than a truncated page. With an Account
        filter, only that account's partition is read (a Query). Without one,
        the whole table is read with a parallel Scan of SCAN_SEGMENTS segments,
        each with its own boto3 resource (they aren't thread-safe).
    Args: account - the Account filter ("" for all); table_factory (tests):
        returns a Table-like object.
    Returns: list of compliance records.
    Exceptions: Propagates DynamoDB errors to the handler.
    """
    if not COMPLIANCE_TABLE:
        return []

    def table():
        if table_factory:
            return table_factory()
        import boto3
        return boto3.session.Session().resource("dynamodb").Table(COMPLIANCE_TABLE)

    if account:
        from boto3.dynamodb.conditions import Key
        return _paginate(table().query, KeyConditionExpression=Key("AccountId").eq(account))
    from concurrent.futures import ThreadPoolExecutor

    def segment(n: int) -> List[Dict[str, Any]]:
        return _paginate(table().scan, Segment=n, TotalSegments=SCAN_SEGMENTS)

    with ThreadPoolExecutor(max_workers=SCAN_SEGMENTS) as pool:
        return [r for part in pool.map(segment, range(SCAN_SEGMENTS)) for r in part]


def load_account_ids(path: str = "") -> List[str]:
    """The accounts listed in cdk.json (accounts.json), for the Account
       dropdown; empty if the file can't be read."""
    import json
    try:
        with open(path or ACCOUNTS_FILE, encoding="utf-8") as f:
            return [str(a.get("accountId")) for a in json.load(f).get("accounts", []) if a.get("accountId")]
    except (OSError, ValueError):
        return []


def filter_options(records: List[Dict[str, Any]], f: Dict[str, Any],
                   status: Optional[Dict[str, Any]] = None,
                   account_ids: Optional[List[str]] = None) -> Dict[str, List[str]]:
    """
    Summary: The values each dropdown offers. They don't depend on reading
        every row, because with an Account filter only that account is read:
        accounts come from cdk.json (accounts.json); engines and regions from
        the scan-status item the metrics publisher writes each cycle; clusters
        from the rows read (all of them, unless there are more than
        MAX_CLUSTER_OPTIONS, in which case only once an account is selected).
        Each falls back to the rows read when its source is missing.
    Args: records (rows read), f (filters), status (scan-status item),
        account_ids (from accounts.json).
    Returns: { "f_account": [...], "f_engine": [...], "f_region": [...], "f_cluster": [...] }.
    """
    def from_rows(attr: str) -> List[str]:
        return sorted({str(r.get(attr, "")) for r in records if r.get(attr)})

    status = status or {}
    clusters = from_rows("ClusterId")
    if len(clusters) > MAX_CLUSTER_OPTIONS and not f.get("account"):
        clusters = []
    return {
        "f_account": sorted(set(account_ids or []) | set(from_rows("AccountId"))) if account_ids else from_rows("AccountId"),
        "f_engine": sorted({str(e) for e in status.get("Engines") or []}) or from_rows("Engine"),
        "f_region": sorted({str(r) for r in status.get("Regions") or []}) or from_rows("Region"),
        "f_cluster": clusters,
    }


def _matches_status(r: Dict[str, Any], status: str) -> bool:
    """True if a record is in the given status bucket ("" matches everything)."""
    if not status:
        return True
    eol = r.get("IsEOL") == "true"
    minor = r.get("IsOutdatedMinor") == "true"
    major = r.get("IsMajorOutdated") == "true"
    if status == "eol":
        return eol
    if status == "extended":
        return r.get("OnExtendedSupport") == "true"
    if status == "major":
        return major
    if status == "minor":
        return minor
    if status == "minor_ok":
        # On the latest minor within its major (regardless of major status).
        return not minor
    if status == "major_ok":
        # No newer major version available (regardless of minor status).
        return not major
    if status == "uptodate":
        # Same definition as the scanner's "up to date" bucket.
        return not (eol or minor or major)
    # Plan states are attached by attach_plans() before filtering.
    if status == "planned":
        return r.get("_plan_state") == "planned"
    if status == "overdue":
        return r.get("_plan_state") == "overdue"
    if status == "unplanned":
        return needs_upgrade(r) and not r.get("_plan_state")
    return False


def query_plans() -> Dict[Tuple[str, str], Dict[str, Any]]:
    """
    Summary: Read every planned-upgrade row from the Ack table.
    Returns: {(AccountId, plan key): row}.
    Exceptions: Propagates DynamoDB errors to the handler.
    """
    if not ACK_TABLE:
        return {}
    import boto3
    tbl = boto3.resource("dynamodb").Table(ACK_TABLE)
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    kwargs: Dict[str, Any] = {}
    while True:
        resp = tbl.scan(**kwargs)
        for item in resp.get("Items", []):
            out[(str(item.get("AccountId", "")), str(item.get("ResourceId", "")))] = item
        if "LastEvaluatedKey" not in resp:
            return out
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def attach_plans(records: List[Dict[str, Any]],
                 plans: Dict[Tuple[str, str], Dict[str, Any]], today: date) -> None:
    """
    Summary: Attach each record's plan (looked up by its plan key, so every
        member of a cluster shares one plan) and plan state, for filtering and
        display. Mutates the records in place under "_plan"/"_plan_state".
    Args: records, plans (from query_plans), today.
    """
    for r in records:
        plan = plans.get((str(r.get("AccountId", "")), plan_key(r)))
        r["_plan"] = plan
        r["_plan_state"] = plan_state(r, plan, today)


def _matches_amvu(r: Dict[str, Any], amvu: str) -> bool:
    """
    Summary: True if a record matches the auto-upgrade filter ("" matches all).
        Values match the stored "true"/"false" exactly, so a row where a setting
        doesn't apply (blank, e.g. the cluster setting on a standalone instance)
        never matches an on/off option for that setting.
    Args: r (record), amvu (an AMVU_OPTIONS key or "").
    Returns: bool.
    """
    if not amvu:
        return True
    inst = r.get("InstanceAutoMinorVersionUpgrade", "")
    clus = r.get("ClusterAutoMinorVersionUpgrade", "")
    if amvu == "inst_on":
        return inst == "true"
    if amvu == "inst_off":
        return inst == "false"
    if amvu == "clus_on":
        return clus == "true"
    if amvu == "clus_off":
        return clus == "false"
    if amvu == "both_on":
        return inst == "true" and clus == "true"
    if amvu == "mismatch":
        return bool(inst) and bool(clus) and inst != clus
    return False


def apply_filters(records: List[Dict[str, Any]], f: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Summary: Filter records by the validated filter set.
    Args: records, f (output of validate_params).
    Returns: the matching records.
    """
    out = []
    for r in records:
        if any(f[field[2:]] and str(r.get(attr, "")) != f[field[2:]]
               for field, (attr, _label) in TEXT_FILTERS.items()):
            continue
        if not _matches_status(r, f["status"]):
            continue
        if not _matches_amvu(r, f["amvu"]):
            continue
        out.append(r)
    return out


def sort_records(records: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
    """
    Summary: Sort records by the chosen option.
    Args: records, sort (a SORT_OPTIONS key).
    Returns: a new sorted list.
    """
    def name(r):
        return str(r.get("ResourceName") or r.get("ResourceId", ""))

    if sort == "extended":
        # On-extended-support rows first, soonest end date first.
        def key(r):
            on = r.get("OnExtendedSupport") == "true"
            return (0 if on else 1, str(r.get("ExtendedSupportEndDate", "")) if on else "", name(r))
        return sorted(records, key=key)
    if sort == "engine":
        return sorted(records, key=lambda r: (str(r.get("Engine", "")),
                                              str(r.get("EngineVersion", "")), name(r)))
    return sorted(records, key=lambda r: (str(r.get("AccountId", "")),
                                          str(r.get("ClusterId", "")), name(r)))


def _plan_cell(r: Dict[str, Any]) -> str:
    """Text for the Planned Upgrade column: date, optional target, and an
       overdue marker. Blank when there's no active plan."""
    state = r.get("_plan_state")
    plan = r.get("_plan") or {}
    if not state:
        return ""
    text = str(plan.get("PlannedUpgradeDate") or plan.get("AckUntil", ""))[:10]
    if plan.get("TargetVersion"):
        text += f" → {plan['TargetVersion']}"
    if state == "overdue":
        text += " (overdue)"
    return text


def render_html(records: List[Dict[str, Any]], endpoint: str = "",
                nav: Optional[Dict[str, Any]] = None) -> str:
    """
    Summary: Render compliance records as an HTML table. All values HTML-escaped.
        When an endpoint is given, rows that need
        an upgrade (or already have a plan) get a Plan button that opens the
        plan form for that database.
    Args: records; endpoint (this function's ARN, "" for no buttons); nav (the
        current page and filters, carried on the Plan button so the view is
        kept).
    Returns: HTML string.
    """
    nav = nav or {}
    rows = []
    for r in records:
        action = ""
        if endpoint and (needs_upgrade(r) or r.get("_plan_state")):
            label = "Edit plan" if r.get("_plan_state") else "Plan"
            action = _action_button(label, endpoint, {
                "edit": {"account": str(r.get("AccountId", "")), "key": plan_key(r)},
                **nav,
            }, small=True)
        # Display the bare resource name (ResourceId now stores the full ARN,
        # which is the unique sort key; ResourceName holds the friendly name).
        cells = [
            r.get("AccountId", ""),
            r.get("ResourceName") or r.get("ResourceId", ""),
            # Parent cluster, so members of the same cluster can be grouped.
            r.get("ClusterId", ""),
            r.get("Engine", ""),
            r.get("EngineVersion", ""),
            r.get("LatestMinorUpgrade", ""),
            r.get("LatestMajorUpgrade", ""),
            r.get("IsEOL", ""),
            # Extended-support column: show the end date the DB must upgrade by if
            # it is currently on extended support; blank otherwise (not yet on it,
            # or a commercial engine that is ineligible).
            r.get("ExtendedSupportEndDate", "") if r.get("OnExtendedSupport") == "true" else "",
            # AutoMinorVersionUpgrade at both levels so a mismatch is visible.
            # Instance is blank on a cluster-only row; Cluster is blank for a
            # standalone instance.
            r.get("InstanceAutoMinorVersionUpgrade", ""),
            r.get("ClusterAutoMinorVersionUpgrade", ""),
            _plan_cell(r),
            # Whether the account's owners will actually receive alert emails.
            # Stored by the scanner each scan; rows from before that show false.
            r.get("EmailSubscribed", "false"),
            r.get("Region", ""), r.get("LastChecked", ""),
        ]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells)
                    + f"<td>{action}</td></tr>")
    header = (
        "<tr><th>Account</th><th>Resource</th><th>Cluster</th><th>Engine</th><th>Version</th>"
        "<th>Latest Minor Upgrade</th><th>Latest Major Upgrade</th>"
        "<th>EOL</th><th>Extended Support Ends</th>"
        "<th>Instance Auto Minor Upgrade</th><th>Cluster Auto Minor Upgrade</th>"
        "<th>Planned Upgrade</th><th>Email Subscribed</th>"
        "<th>Region</th><th>Last Checked</th><th></th></tr>"
    )
    if not rows:
        body = "<tr><td colspan='16'>No records found.</td></tr>"
    else:
        body = "".join(rows)
    return f"<table>{header}{body}</table>"


def _select(name: str, label: str, options: List[tuple], selected: str,
            css_class: str = "") -> str:
    """Render one escaped <select>. options are (value, text) pairs; css_class
       is an optional class on the label for distinct styling."""
    # Each <option> is two adjacent f-strings joined on purpose, with every
    # value passed through html.escape (semgrep string-concat-in-list).
    opts = "".join(
        f"<option value=\"{html.escape(v)}\"{' selected' if v == selected else ''}>"  # nosemgrep: string-concat-in-list
        f"{html.escape(t)}</option>"
        for v, t in options
    )
    cls = f" class=\"{html.escape(css_class)}\"" if css_class else ""
    return (f"<label{cls}>{html.escape(label)}"
            f"<select name=\"{html.escape(name)}\">{opts}</select></label>")


def render_filter_bar(records: List[Dict[str, Any]], f: Dict[str, Any],
                      endpoint: str, options: Optional[Dict[str, List[str]]] = None) -> str:
    """
    Summary: Render the filter controls. Dropdown choices come from the data,
        so new accounts, engines, regions and clusters appear automatically.
        Apply and Clear re-invoke this Lambda through <cwdb-action>.
    Args: records (rows read, for option values), f (current filters),
        endpoint (this function's ARN), options (dropdown values from
        filter_options; computed from records when not given).
    Returns: HTML string.
    """
    # Sort comes first and is styled differently, since it orders the table
    # rather than narrowing it.
    parts = [_select("f_sort", "Sort", list(SORT_OPTIONS.items()), f["sort"],
                     css_class="fb-sort")]
    # Rows: a page size, or All to turn paging off. Includes a custom page size
    # set through the widget's limit param so the current state is selectable.
    rows_opts = list(ROWS_OPTIONS.items())
    current_rows = _rows_value(f)
    if current_rows not in ROWS_OPTIONS:
        rows_opts.insert(0, (current_rows, f"{current_rows} per page"))
    parts.append(_select("f_rows", "Rows", rows_opts, current_rows))
    options = options or filter_options(records, f)
    for field, (attr, label) in TEXT_FILTERS.items():
        values = list(options.get(field, []))
        current = f[field[2:]]
        if current and current not in values:
            values.append(current)  # keep a selected value visible
        parts.append(_select(field, label, [("", "All")] + [(v, v) for v in values], current))
    parts.append(_select("f_status", "Status",
                         [("", "All")] + list(STATUS_OPTIONS.items()), f["status"]))
    parts.append(_select("f_amvu", "Auto-upgrade",
                         [("", "All")] + list(AMVU_OPTIONS.items()), f["amvu"]))
    buttons = (
        "<span class=\"fb-actions\">"
        + _action_button("Apply", endpoint, {"page": 1}, primary=True)
        + _action_button("Clear", endpoint, {"reset": True})
        + "</span>"
    )
    return f"<form class=\"fb\">{''.join(parts)}{buttons}</form>"


# Compact styling for the filter bar and pager. CloudWatch's default styles size
# form controls generously; these keep the bar to one tight, wrapping row of
# small labelled dropdowns so it doesn't crowd the table.
WIDGET_CSS = (
    "<style>"
    ".fb{display:flex;flex-wrap:wrap;align-items:flex-end;gap:4px 8px;"
    "margin:0 0 4px 0;padding:0}"
    ".fb label{display:flex;flex-direction:column;font-size:11px;"
    "line-height:14px;margin:0;opacity:.8}"
    ".fb select{font-size:12px;height:24px;padding:0 4px;margin:2px 0 0 0;"
    "width:auto;min-width:80px;max-width:180px}"
    # Sort: blue accent and a divider so it reads as separate from the filters.
    # Semi-transparent background works on both light and dark dashboard themes.
    ".fb label.fb-sort{color:#0972d3;font-weight:bold;opacity:1;"
    "padding-right:10px;margin-right:2px;border-right:1px solid rgba(128,128,128,.4)}"
    ".fb label.fb-sort select{border:1px solid #0972d3;"
    "background-color:rgba(9,114,211,.12);font-weight:bold}"
    ".fb-actions{display:flex;gap:4px;margin-left:4px}"
    ".fb .btn,.pg .btn{font-size:12px;line-height:20px;padding:1px 10px;margin:0}"
    ".pg{display:flex;align-items:center;gap:6px;font-size:12px;margin:2px 0 4px 0}"
    ".btn.btn-row{font-size:11px;line-height:16px;padding:0 6px;margin:0;white-space:nowrap}"
    # Plan form and status message.
    ".plan{display:flex;flex-wrap:wrap;align-items:flex-end;gap:4px 8px;padding:6px;"
    "margin:0 0 6px 0;border:1px solid #0972d3;background-color:rgba(9,114,211,.06)}"
    ".plan .plan-title{width:100%;font-size:12px;font-weight:bold}"
    ".plan .plan-note{width:100%;font-size:11px;opacity:.8}"
    ".plan label{display:flex;flex-direction:column;font-size:11px;margin:0}"
    ".plan input,.plan select{font-size:12px;height:24px;padding:0 4px;margin:2px 0 0 0}"
    ".plan .btn{font-size:12px;line-height:20px;padding:1px 10px;margin:0}"
    ".msg{font-size:12px;padding:3px 6px;margin:0 0 4px 0;border-left:3px solid #0972d3}"
    ".msg.err{border-left-color:#d91515}.msg.warn{border-left-color:#8d6605}"
    ".leftover{margin:6px 0 0 0;font-size:12px}"
    ".leftover table{border-collapse:collapse}"
    ".leftover th,.leftover td{padding:1px 6px;text-align:left}"
    "</style>"
)


def _action_button(label: str, endpoint: str, payload: Dict[str, Any],
                   primary: bool = False, small: bool = False,
                   confirmation: str = "") -> str:
    """
    Summary: Render a button that re-invokes this Lambda with a JSON payload via
        <cwdb-action action="call">. The payload is HTML-escaped so values from
        the data can't break out of the element.
    Args: label, endpoint (this function's ARN), payload, primary (style),
        small (compact row button), confirmation (optional confirm prompt).
    Returns: HTML string.
    """
    cls = "btn btn-primary" if primary else "btn"
    if small:
        cls += " btn-row"
    confirm = f" confirmation=\"{html.escape(confirmation)}\"" if confirmation else ""
    body = html.escape(json.dumps(payload), quote=False)
    return (f"<a class=\"{cls}\">{html.escape(label)}</a>"
            f"<cwdb-action action=\"call\" endpoint=\"{html.escape(endpoint)}\"{confirm}>"
            f"{body}</cwdb-action>")


def _applied_filters(f: Dict[str, Any]) -> Dict[str, str]:
    """The current filter selections as form-field values, so Prev/Next can
       carry them and paging stays within the filtered results."""
    carried = {field: f[field[2:]] for field in TEXT_FILTERS}
    carried.update({"f_status": f["status"], "f_amvu": f["amvu"],
                    "f_sort": f["sort"], "f_rows": _rows_value(f)})
    return carried


def _rows_value(f: Dict[str, Any]) -> str:
    """The Rows dropdown value for the current state ("all" or a page size).
       A custom page size from the widget's limit param is passed through."""
    return "all" if f.get("show_all") else str(f["limit"])


def _target_options(records: List[Dict[str, Any]]) -> List[str]:
    """Upgrade targets offered in the plan form: the records' latest minor and
       major targets that look like versions (skips placeholders)."""
    seen: List[str] = []
    for r in records:
        for k in ("LatestMinorUpgrade", "LatestMajorUpgrade"):
            v = str(r.get(k, "") or "")
            if v and v[0].isdigit() and v not in seen:
                seen.append(v)
    return seen


def render_plan_form(covered: List[Dict[str, Any]], account: str, key: str,
                     plan: Optional[Dict[str, Any]], endpoint: str,
                     nav: Dict[str, Any], today: date,
                     values: Optional[Dict[str, str]] = None) -> str:
    """
    Summary: The plan form for one database (or cluster): planned date, target
        version and ticket, with Save / Remove plan / Cancel. Shows the support
        deadline the date can't go past. Save re-invokes this Lambda, which
        reads the entered values from widgetContext.forms.all.
    Args: covered (records the plan applies to), account, key (plan key),
        plan (existing Ack row or None), endpoint, nav (page + filters to
        return to), today, values (previously entered values to redisplay).
    Returns: HTML string.
    """
    plan = plan or {}
    values = values or {}
    first = covered[0]
    if first.get("ClusterId"):
        what = f"cluster {first['ClusterId']} ({len(covered)} instance{'s' if len(covered) != 1 else ''})"
    else:
        what = f"instance {first.get('ResourceName') or first.get('ResourceId', '')}"
    deadline, reason = plan_deadline(covered, today)
    note = (f"Must be on or before {deadline.isoformat()}, when {reason}."
            if deadline else "No support deadline applies.")
    if first.get("ClusterId"):
        note += " The plan applies to every instance in the cluster."
    date_val = values.get("p_date") or str(plan.get("PlannedUpgradeDate") or "")[:10]
    target_val = values.get("p_target", plan.get("TargetVersion", ""))
    ticket_val = values.get("p_ticket", plan.get("Ticket", ""))
    max_attr = f" max=\"{deadline.isoformat()}\"" if deadline else ""
    targets = _target_options(covered)
    target_select = _select("p_target", "Target version",
                            [("", "Not set")] + [(t, t) for t in targets], str(target_val))
    ref = {"account": account, "key": key}
    buttons = (_action_button("Save plan", endpoint, {"save": ref, **nav}, primary=True)
               + _action_button("Cancel", endpoint, dict(nav)))
    if plan:
        buttons += _action_button("Remove plan", endpoint, {"clear_plan": ref, **nav},
                                  confirmation="Remove the planned upgrade for this database instance?")
    return (
        "<form class=\"plan\">"
        f"<div class=\"plan-title\">Plan upgrade for {html.escape(what)} "
        f"in account {html.escape(account)}</div>"
        "<label>Planned upgrade date (YYYY-MM-DD, UTC)"
        f"<input type=\"date\" name=\"p_date\" value=\"{html.escape(date_val)}\" "
        f"min=\"{today.isoformat()}\"{max_attr}></label>"
        f"{target_select}"
        "<label>Ticket / change ID (optional)"
        f"<input type=\"text\" name=\"p_ticket\" maxlength=\"{MAX_TICKET_LEN}\" "
        f"value=\"{html.escape(str(ticket_val))}\"></label>"
        f"<span class=\"fb-actions\">{buttons}</span>"
        f"<div class=\"plan-note\">{html.escape(note)} Emails about this database instance "
        "stop until the planned date; if it's still outdated after that date, it's "
        "marked overdue and emails resume.</div>"
        "</form>"
    )


def render_page(all_records: List[Dict[str, Any]], f: Dict[str, Any],
                endpoint: str, today: Optional[date] = None, message: str = "",
                error: bool = False, edit: Optional[Dict[str, Any]] = None,
                options: Optional[Dict[str, List[str]]] = None,
                leftover: Optional[List[Dict[str, Any]]] = None) -> str:
    """
    Summary: Filter, sort and paginate the records, then render the full widget
        (optional status message, optional plan form, filter bar, page summary
        with Prev/Next, table). A page number past the end is clamped to the
        last page. Records should already have plans attached (attach_plans).
    Args: all_records, f (validated filters, incl. limit = page size and page),
        endpoint (this function's ARN), today, message (status text to show),
        error (style the message as an error), edit (plan form to show:
        {"account", "key", "covered", "plan", "values"}), leftover (plans that
        no longer match a database, from find_leftover_plans, listed below the
        table).
    Returns: HTML string.
    Functions: apply_filters, sort_records, render_filter_bar, render_html,
        render_plan_form, render_leftover_plans, _action_button,
        _applied_filters.
    """
    today = today or date.today()
    matched = sort_records(apply_filters(all_records, f), f["sort"])
    totals = f"{len(matched)} matching ({len(all_records)} total)"
    carried = _applied_filters(f)
    head = WIDGET_CSS
    if message:
        # Text node, so quotes don't need escaping; <, > and & still are.
        head += (f"<div class=\"msg{' err' if error else ''}\">"
                 f"{html.escape(message, quote=False)}</div>")

    def nav_for(page: int) -> Dict[str, Any]:
        return {"page": page, "filters": carried}

    if f.get("show_all"):
        # No paging: render every match (up to the safety ceiling) and let the
        # widget scroll.
        shown = matched[:MAX_ALL_ROWS]
        if len(matched) > MAX_ALL_ROWS:
            note = (f"Showing the first {MAX_ALL_ROWS} of {totals}. "
                    f"Narrow the filters or switch Rows to a page size to see the rest.")
        else:
            note = f"Showing all · {totals}"
        summary = f"<div class=\"pg\"><span>{html.escape(note)}</span></div>"
        page = 1
        body = summary + render_html(shown, endpoint, nav_for(1))
    else:
        size = f["limit"]
        pages = max(1, -(-len(matched) // size))  # ceiling division
        page = min(f["page"], pages)
        shown = matched[(page - 1) * size: page * size]
        buttons = []
        if page > 1:
            buttons.append(_action_button("Prev", endpoint, nav_for(page - 1)))
        if page < pages:
            buttons.append(_action_button("Next", endpoint, nav_for(page + 1)))
        summary = (f"<div class=\"pg\"><span>Page {page} of {pages} · {totals}</span>"
                   f"{''.join(buttons)}</div>")
        body = summary + render_html(shown, endpoint, nav_for(page))

    if edit:
        head += render_plan_form(edit["covered"], edit["account"], edit["key"],
                                 edit.get("plan"), endpoint, nav_for(page), today,
                                 edit.get("values"))
    return (head + render_filter_bar(all_records, f, endpoint, options) + body
            + render_leftover_plans(leftover or [], endpoint, nav_for(page)))


def parse_plan_action(event: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """
    Summary: Read a plan action (edit / save / clear_plan) from a button payload
        and validate its target. Only the payload of the button
        that was clicked counts, never the widget's stored params, so someone
        who can edit the dashboard can't make every render change a plan.
    Args: event.
    Returns: (action, account, plan key) or None when no plan action was sent.
    Exceptions: ValueError if the payload is malformed.
    """
    for action in ("edit", "save", "clear_plan"):
        ref = event.get(action)
        if ref is None:
            continue
        if not isinstance(ref, dict):
            raise ValueError("invalid plan action")
        account = ref.get("account")
        key = ref.get("key")
        if not (isinstance(account, str) and ACCOUNT_RE.match(account)
                and isinstance(key, str) and PLAN_KEY_RE.match(key)
                and key.split(":")[4] == account):
            raise ValueError("invalid plan target")
        return action, account, key
    return None


def _form_values(event: Dict[str, Any]) -> Dict[str, Any]:
    """The values CloudWatch submitted from the widget's form controls."""
    forms = ((event.get("widgetContext", {}) or {}).get("forms", {}) or {}).get("all", {}) or {}
    return forms if isinstance(forms, dict) else {}


def validate_plan_inputs(values: Dict[str, Any], covered: List[Dict[str, Any]],
                         today: date) -> Tuple[Optional[Dict[str, str]], str]:
    """
    Summary: Validate the plan form: date (within the support deadline), target
        version (one of the offered targets, or none) and optional ticket.
    Args: values (form values), covered (records the plan applies to), today.
    Returns: ({"date", "target", "ticket"}, "") when valid, else (None, error).
    """
    d, err = validate_plan_date(values.get("p_date"), covered, today)
    if err:
        return None, err
    target = values.get("p_target") or ""
    if not isinstance(target, str) or (target and target not in _target_options(covered)):
        return None, "Choose a target version from the list."
    ticket = values.get("p_ticket") or ""
    if not isinstance(ticket, str) or len(ticket) > MAX_TICKET_LEN or \
            any(ord(c) < 32 for c in ticket):
        return None, f"The ticket / change ID must be plain text up to {MAX_TICKET_LEN} characters."
    return {"date": d.isoformat(), "target": target, "ticket": ticket.strip()}, ""


def save_plan(account: str, key: str, plan: Dict[str, str]) -> None:
    """
    Summary: Write a planned upgrade to the Ack table. AckUntil is set to the
        planned date so the notification handler holds emails until then
        (unless the database reaches TargetVersion first; see
        common.plans.plan_state).
    Args: account, key (plan key), plan (validated inputs: date, target,
        ticket, and resource_uid, the database's RDS resource ID or "").
    """
    import boto3
    item = {
        "AccountId": account,
        "ResourceId": key,
        "AckUntil": plan["date"],
        "PlannedUpgradeDate": plan["date"],
        "SetAt": datetime.now(timezone.utc).isoformat(),
        "Source": "dashboard",
    }
    if plan.get("resource_uid"):
        # RDS's resource ID of the database the plan is for, so a database
        # recreated later under the same name (same ARN) doesn't inherit it.
        item["PlanResourceUid"] = plan["resource_uid"]
    if plan["target"]:
        item["TargetVersion"] = plan["target"]
    if plan["ticket"]:
        item["Ticket"] = plan["ticket"]
    boto3.resource("dynamodb").Table(ACK_TABLE).put_item(Item=item)
    log.info(f"planned upgrade saved: account={account} key={key} date={plan['date']}")


def delete_plan(account: str, key: str) -> None:
    """Remove a planned upgrade from the Ack table."""
    import boto3
    boto3.resource("dynamodb").Table(ACK_TABLE).delete_item(
        Key={"AccountId": account, "ResourceId": key})
    log.info(f"planned upgrade removed: account={account} key={key}")


def load_scan_status() -> Optional[Dict[str, Any]]:
    """
    Summary: Read the latest cycle's scan-status item (written by the metrics
        publisher) with one GetItem. A missing table name, missing item or read
        error returns None, so the banner never breaks the widget.
    Returns: the item ({LastCycle, FailedAccounts: [{accountId, error}],
        FailedAccountCount, PartialAccounts, PartialAccountCount, Engines,
        Regions}) or None.
    """
    if not HISTORY_TABLE:
        return None
    try:
        import boto3
        resp = boto3.resource("dynamodb").Table(HISTORY_TABLE).get_item(Key=STATUS_KEY)
        return resp.get("Item")
    except Exception:
        log.warning("scan status read failed", exc_info=True)
        return None


def _listed(status: Optional[Dict[str, Any]], items_key: str, count_key: str) -> Tuple[List[Dict[str, Any]], int]:
    """The listed entries and the total count from the scan-status item.
       The publisher stores at most 50 entries plus the total, so the item
       stays small when many accounts are affected at once."""
    items = [f for f in ((status or {}).get(items_key) or []) if isinstance(f, dict)]
    try:
        total = max(int((status or {}).get(count_key) or 0), len(items))
    except (TypeError, ValueError):
        total = len(items)
    return items, total


def render_scan_banner(status: Optional[Dict[str, Any]]) -> str:
    """
    Summary: Warnings above the table about the latest cycle: accounts whose
        scan failed (their rows are from their last successful scan), and
        accounts where only some regions failed (those regions' rows are from
        their last successful scan and aren't in this cycle's counts).
    Args: status - output of load_scan_status.
    Returns: HTML (empty when nothing failed).
    """
    out = []
    failed, total = _listed(status, "FailedAccounts", "FailedAccountCount")
    if failed:
        shown = failed[:MAX_FAILED_SHOWN]
        parts = [f"{f.get('accountId', '')} ({f.get('error', '')})" for f in shown]
        more = f" and {total - len(shown)} more" if total > len(shown) else ""
        text = (f"Latest scan failed for {total} account(s): {'; '.join(parts)}{more}. "
                "Their rows below are from their last successful scan.")
        out.append(f"<div class=\"msg err\">{html.escape(text, quote=False)}</div>")
    partial, total = _listed(status, "PartialAccounts", "PartialAccountCount")
    if partial:
        shown = partial[:MAX_FAILED_SHOWN]
        # One entry per account, built from two adjacent f-strings joined on
        # purpose (semgrep string-concat-in-list).
        parts = [f"{p.get('accountId', '')} in {', '.join(str(r) for r in (p.get('regions') or []))} "  # nosemgrep: string-concat-in-list
                 f"({p.get('error', '')})" for p in shown]
        more = f" and {total - len(shown)} more" if total > len(shown) else ""
        text = (f"Latest scan was partial for {total} account(s), some regions failed: {'; '.join(parts)}{more}. "
                "Rows in those regions are from their last successful scan and aren't in this scan's counts.")
        out.append(f"<div class=\"msg warn\">{html.escape(text, quote=False)}</div>")
    return "".join(out)


def find_leftover_plans(records: List[Dict[str, Any]],
                        plans: Dict[Tuple[str, str], Dict[str, Any]],
                        account: str = "") -> List[Dict[str, Any]]:
    """
    Summary: Plans that no longer apply to any database, so they can be
        removed from the dashboard: either no compliance row has the plan's key
        (the database was deleted or renamed), or the database with that key
        was created after the plan was set (its RDS resource ID differs). Such
        a plan holds no emails. (A plan saved before resource IDs were
        recorded would still apply to a database recreated with that exact
        ARN, so removing it matters.) Only accounts whose rows were read are checked:
        with an Account filter, other accounts' plans aren't reported.
    Args: records (rows read), plans (from query_plans), account (the Account
        filter, "" for all).
    Returns: [{"account", "key", "plan", "reason"}], sorted by account and key.
    """
    by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in records:
        acct = str(r.get("AccountId", ""))
        by_key.setdefault((acct, plan_key(r)), []).append(r)
        # Older acks were keyed by the record's own ResourceId.
        by_key.setdefault((acct, str(r.get("ResourceId", ""))), []).append(r)
    out = []
    for (acct, key), plan in sorted(plans.items()):
        if account and acct != account:
            continue
        rows = by_key.get((acct, key))
        if not rows:
            reason = "database no longer exists"
        elif not plan_matches_database(rows[0], plan):
            reason = "set on an earlier database with this name"
        else:
            continue
        out.append({"account": acct, "key": key, "plan": plan, "reason": reason})
    return out


def render_leftover_plans(leftover: List[Dict[str, Any]], endpoint: str,
                          nav: Dict[str, Any]) -> str:
    """
    Summary: The "Plans that no longer match a database" list below the table,
        each with a Remove button (clear_plan). Shows at most
        MAX_LEFTOVER_SHOWN entries and counts the rest. All values escaped.
    Args: leftover (from find_leftover_plans), endpoint (this function's ARN),
        nav (current page and filters, kept after a removal).
    Returns: HTML string ("" when there are none).
    """
    if not leftover:
        return ""
    rows = []
    for o in leftover[:MAX_LEFTOVER_SHOWN]:
        plan = o["plan"]
        name = o["key"].split(":")[-1]
        when = str(plan.get("PlannedUpgradeDate") or plan.get("AckUntil") or "")[:10]
        button = _action_button("Remove", endpoint, {
            "clear_plan": {"account": o["account"], "key": o["key"]}, **nav,
        }, small=True, confirmation=f"Remove the leftover planned upgrade for {name}?") if endpoint else ""
        cells = [o["account"], name, when, str(plan.get("TargetVersion") or ""), o["reason"]]
        rows.append("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in cells)
                    + f"<td>{button}</td></tr>")
    more = len(leftover) - MAX_LEFTOVER_SHOWN
    note = f" Showing {MAX_LEFTOVER_SHOWN}; {more} more not shown." if more > 0 else ""
    title = (f"Plans that no longer match a database ({len(leftover)}). They don't hold "
             f"emails for any current database; remove the ones you no longer need.{note}")
    head = "".join(f"<th>{h}</th>" for h in ("Account", "Database", "Planned", "Target", "Why", ""))
    return (f"<div class=\"leftover\"><div class=\"msg warn\">{html.escape(title, quote=False)}</div>"
            f"<table><tr>{head}</tr>{''.join(rows)}</table></div>")


def handle(event: Dict[str, Any], endpoint: str, records: List[Dict[str, Any]],
           plans: Dict[Tuple[str, str], Dict[str, Any]], today: date,
           save=save_plan, delete=delete_plan, reload=None,
           scan_status: Optional[Dict[str, Any]] = None,
           account_ids: Optional[List[str]] = None) -> str:
    """
    Summary: Apply any plan action, then render the page. Saves only happen
        for a plan key that matches a database currently in the compliance
        table, so a crafted payload can't create arbitrary rows. A removal is
        also allowed for a leftover plan (one whose database is gone), but only
        when that plan row exists, so nothing else can be deleted.
    Args: event, endpoint, records, plans, today; save/delete/reload are
        injectable for tests (reload re-reads plans after a write).
    Returns: HTML string.
    Exceptions: ValueError for malformed input.
    """
    filters = validate_params(event)
    action = parse_plan_action(event)
    message, error, edit = "", False, None
    if action:
        kind, account, key = action
        covered = [r for r in records
                   if str(r.get("AccountId", "")) == account and plan_key(r) == key]
        existing = plans.get((account, key))
        if existing is not None and covered and not plan_matches_database(covered[0], existing):
            # Set on an earlier database with this name: the form starts empty
            # for this database (Remove is in the leftover-plans list).
            existing_for_form = None
        else:
            existing_for_form = existing
        if not covered and kind == "clear_plan" and existing is not None:
            # A leftover plan whose database is gone: removal only (the row
            # must exist in the Ack table, so nothing else can be deleted).
            delete(account, key)
            message = "Leftover planned upgrade removed."
            plans = reload() if reload else plans
        elif not covered:
            message, error = "That database instance is no longer in the compliance table.", True
        elif kind == "edit":
            edit = {"account": account, "key": key, "covered": covered, "plan": existing_for_form}
        elif kind == "save":
            values = _form_values(event)
            if "p_date" not in values:
                message, error = ("The plan form values didn't reach the widget. "
                                  "Try Save again, or refresh the dashboard."), True
                edit = {"account": account, "key": key, "covered": covered, "plan": existing_for_form}
            else:
                plan, err = validate_plan_inputs(values, covered, today)
                if err:
                    message, error = err, True
                    edit = {"account": account, "key": key, "covered": covered,
                            "plan": existing_for_form, "values": {k: str(values.get(k) or "")
                                                         for k in ("p_date", "p_target", "p_ticket")}}
                else:
                    plan["resource_uid"] = next(
                        (str(r["PlanResourceUid"]) for r in covered if r.get("PlanResourceUid")), "")
                    save(account, key, plan)
                    message = f"Planned upgrade saved for {plan['date']}."
                    plans = reload() if reload else plans
        elif kind == "clear_plan":
            delete(account, key)
            message = "Planned upgrade removed."
            plans = reload() if reload else plans
    attach_plans(records, plans, today)
    options = filter_options(records, filters, scan_status, account_ids)
    leftover = find_leftover_plans(records, plans, filters.get("account", ""))
    page = render_page(records, filters, endpoint, today, message, error, edit, options,
                       leftover)
    banner = render_scan_banner(scan_status)
    # The banner goes right after the stylesheet so it's styled like other messages.
    return page.replace(WIDGET_CSS, WIDGET_CSS + banner, 1) if banner else page


def handler(event: Dict[str, Any], context: Any) -> str:
    """
    Summary: Widget entry point. Returns HTML; on any error returns a safe
        generic message (no internal detail leaked).
    Args: event, context.
    Returns: HTML string.
    Functions: handle, query_all, query_plans.
    Exceptions: None escape to the caller (returns safe HTML on error).
    """
    if event.get("describe"):
        return ("RDS/Aurora per-instance version compliance detail from DynamoDB, "
                "with filters and planned upgrades.")
    try:
        endpoint = getattr(context, "invoked_function_arn", "") or ""
        # Validated first, so the Account filter can narrow the read to one
        # partition. A plan action for another account finds no rows and is
        # refused by handle().
        account = validate_params(event).get("account", "")
        return handle(event, endpoint, query_all(account), query_plans(), date.today(),
                      reload=query_plans, scan_status=load_scan_status(),
                      account_ids=load_account_ids())
    except ValueError:
        return "<p>Invalid widget parameters.</p>"
    except Exception:  # fail-closed, no internal details
        # exc_info logs the traceback to CloudWatch for operators; the caller
        # still gets only the generic message (no internal detail leaked).
        log.warning("widget render failed", exc_info=True)
        return "<p>Unable to load compliance detail.</p>"
