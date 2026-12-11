"""
Date: August 29, 2026
Summary: Tests for metrics_publisher pure logic: only metrics something reads
    are published (3 per account for alarms and bar graphs, plus the estate
    totals the estate graphs read), metrics stay low-cardinality,
    account groups are applied, and summary collection/serialization
    round-trips.
Inputs: None.
Outputs: pytest test results.
"""

import json
import pytest

from hypothesis import given
from hypothesis import strategies as st

import index


def _summary(eol=0, outdated=0, major=0, buckets=None, by_engine=None,
             extended=0, extended_by_engine=None):
    return {
        "accountId": "222222222222",
        "total": (buckets or {}).get("_total", 3),
        "eolCount": eol,
        "outdatedMinorCount": outdated,
        "outdatedMajorCount": major,
        "extendedSupportCount": extended,
        "buckets": buckets or {
            "eol": 1, "majorOnly": 1, "minorOnly": 1, "minorAndMajor": 0, "upToDate": 0,
        },
        "byEngine": by_engine or {"postgres": 2, "aurora-mysql": 1},
        "extendedByEngine": extended_by_engine or {},
        "errors": [],
    }


def _names(data):
    return [d["MetricName"] for d in data]


def test_per_account_metrics_are_only_the_three_read_by_alarms_and_bars():
    data = index.build_metric_data(_summary(), "Group001")
    assert sorted(_names(data)) == [
        "EOLDatabaseInstanceCount", "OutdatedMajorVersionCount", "OutdatedMinorVersionCount"]


def test_estate_totals_are_only_what_the_estate_graphs_read(monkeypatch):
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", ["postgres"])
    data = index.build_estate_metric_data([_summary()])
    no_dims = sorted(d["MetricName"] for d in data if not d["Dimensions"])
    assert no_dims == ["AccountsScanFailed", "EOLDatabaseInstanceCount",
                       "ExtendedSupportDatabaseInstanceCount",
                       "OutdatedMajorVersionCount", "OutdatedMinorVersionCount",
                       "StatusUpToDate"]
    assert [d["MetricName"] for d in data if d["Dimensions"]] == [
        "ExtendedSupportDatabaseInstanceCount"]


def _engine_totals(data):
    return {d["Dimensions"][0]["Value"]: d["Value"] for d in data if d["Dimensions"]}


def test_estate_emits_zero_per_eligible_engine_when_none_on_extended(monkeypatch):
    # Always emit a per-engine line (flat 0) so the graph never shows "No data"
    # for a configured eligible engine.
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", ["aurora-postgresql", "aurora-mysql"])
    data = index.build_estate_metric_data([_summary(extended=0, extended_by_engine={})])
    assert _engine_totals(data) == {"aurora-postgresql": 0.0, "aurora-mysql": 0.0}


def test_estate_keeps_runtime_engine_not_in_config(monkeypatch):
    # Defensive: an engine on extended support at runtime but absent from the
    # configured eligible list must NOT be dropped.
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", ["aurora-postgresql"])
    data = index.build_estate_metric_data([_summary(extended=1, extended_by_engine={"mariadb": 1})])
    assert _engine_totals(data) == {"aurora-postgresql": 0.0, "mariadb": 1.0}


def test_compliance_metric_removed():
    data = index.build_metric_data(_summary())
    assert "CompliancePercentage" not in _names(data)


def test_metric_data_is_low_cardinality():
    data = index.build_metric_data(_summary(), "Group001")
    for datum in data:
        dim_names = {d["Name"] for d in datum["Dimensions"]}
        # Only AccountId / AccountGroup / Engine allowed, never a resource id.
        assert dim_names.issubset({"AccountId", "AccountGroup", "Engine"})


# --- Account groups ------------------------------------------------------------

def _dims(datum):
    return {d["Name"]: d["Value"] for d in datum["Dimensions"]}


def test_bar_graph_metrics_carry_account_group():
    data = index.build_metric_data(_summary(), "Group002")
    for name in ["EOLDatabaseInstanceCount", "OutdatedMinorVersionCount",
                 "OutdatedMajorVersionCount"]:
        [datum] = [d for d in data if d["MetricName"] == name]
        assert _dims(datum) == {"AccountId": "222222222222", "AccountGroup": "Group002"}


def test_missing_group_publishes_as_ungrouped():
    data = index.build_metric_data(_summary())
    [datum] = [d for d in data if d["MetricName"] == "EOLDatabaseInstanceCount"]
    assert _dims(datum)["AccountGroup"] == index.UNGROUPED


def test_load_account_groups(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": [
        {"accountId": "222222222222", "group": "Group001"},
        {"accountId": "333333333333", "group": "Group002", "regions": ["us-east-1"]},
    ]}))
    assert index.load_account_groups(str(path)) == {
        "222222222222": "Group001", "333333333333": "Group002"}


def test_load_account_groups_missing_file_returns_empty(tmp_path):
    assert index.load_account_groups(str(tmp_path / "missing.json")) == {}


# --- Estate totals ------------------------------------------------------------

def test_estate_totals_sum_every_account(monkeypatch):
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", ["postgres", "mysql"])
    a = _summary(eol=2, outdated=3, major=1, extended=1,
                 extended_by_engine={"postgres": 1})
    b = dict(_summary(eol=1, outdated=0, major=4, extended=2,
                      extended_by_engine={"postgres": 1, "mariadb": 1}),
             accountId="333333333333")
    data = index.build_estate_metric_data([a, b])
    totals = {d["MetricName"]: d["Value"] for d in data if not d["Dimensions"]}
    assert totals["EOLDatabaseInstanceCount"] == 3.0
    assert totals["OutdatedMinorVersionCount"] == 3.0
    assert totals["OutdatedMajorVersionCount"] == 5.0
    assert totals["ExtendedSupportDatabaseInstanceCount"] == 3.0
    assert totals["StatusUpToDate"] == 0.0
    assert "DatabaseInstanceCount" not in totals
    engines = {_dims(d)["Engine"]: d["Value"] for d in data if d["Dimensions"]}
    # Every eligible engine is emitted, plus any seen at runtime.
    assert engines == {"postgres": 2.0, "mysql": 0.0, "mariadb": 1.0}
    # No estate datum is per account.
    assert all("AccountId" not in _dims(d) for d in data)


def test_failed_account_adds_nothing_to_estate_totals():
    failed = {"accountId": "444444444444", "error": "x", "total": 0, "eolCount": 0,
              "outdatedMinorCount": 0, "compliancePct": 100}
    data = index.build_estate_metric_data([failed])
    assert all(d["Value"] == 0.0 for d in data)


class _FakeCw:
    def __init__(self):
        self.batches = []

    def put_metric_data(self, Namespace, MetricData):
        assert len(MetricData) <= 20
        self.batches.append(MetricData)


def test_publish_sends_per_account_and_estate_metrics(monkeypatch):
    cw = _FakeCw()
    monkeypatch.setattr(index, "client", lambda name: cw)
    count = index.publish_metrics([_summary()], {"222222222222": "Group001"})
    sent = [d for batch in cw.batches for d in batch]
    assert count == len(sent)
    assert any(d["MetricName"] == "EOLDatabaseInstanceCount"
               and _dims(d).get("AccountGroup") == "Group001" for d in sent)
    assert any(d["MetricName"] == "EOLDatabaseInstanceCount" and not d["Dimensions"]
               for d in sent)


@pytest.mark.parametrize("event", [{}, {"summaries": [{"accountId": "222222222222", "eolCount": 0}]},
                                   {"accounts": "222222222222"}])
def test_only_the_state_machine_input_is_accepted(monkeypatch, event):
    monkeypatch.setattr(index, "publish_metrics", lambda s: (_ for _ in ()).throw(AssertionError("no metrics")))
    with pytest.raises(ValueError):
        index.handler(event, None)


@given(st.integers(0, 100), st.integers(0, 100), st.integers(0, 100))
def test_problem_count_metric_values(eol, outdated, major):
    data = index.build_metric_data(_summary(eol=eol, outdated=outdated, major=major))
    by_name = {d["MetricName"]: d["Value"] for d in data}
    assert by_name["EOLDatabaseInstanceCount"] == float(eol)
    assert by_name["OutdatedMinorVersionCount"] == float(outdated)
    assert by_name["OutdatedMajorVersionCount"] == float(major)


@given(st.integers(0, 50), st.integers(0, 50), st.integers(0, 50))
def test_summary_json_roundtrip(eol, outdated, major):
    s = _summary(eol=eol, outdated=outdated, major=major)
    assert json.loads(json.dumps(s)) == s


# --- Failed scans ------------------------------------------------------------

def _failed(account="444444444444"):
    # Shape of the Step Functions catch output.
    return {"accountId": account, "scanFailed": True,
            "error": {"Error": "ClientError", "Cause": json.dumps({"errorMessage": "AccessDenied"})}}


def test_failed_scan_publishes_no_per_account_metrics(monkeypatch):
    cw = _FakeCw()
    monkeypatch.setattr(index, "client", lambda name: cw)
    index.publish_metrics([_summary(), _failed()], {"222222222222": "Group001",
                                                    "444444444444": "Group001"})
    sent = [d for batch in cw.batches for d in batch]
    assert not any(_dims(d).get("AccountId") == "444444444444" for d in sent)
    assert any(_dims(d).get("AccountId") == "222222222222" for d in sent)


def test_failed_scan_is_counted_not_added_to_estate_totals(monkeypatch):
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", [])
    data = index.build_estate_metric_data([_summary(eol=2), _failed(), _failed("555555555555")])
    totals = {d["MetricName"]: d["Value"] for d in data if not d["Dimensions"]}
    assert totals["AccountsScanFailed"] == 2.0
    assert totals["EOLDatabaseInstanceCount"] == 2.0


def test_estate_reports_zero_failed_scans_when_all_succeed(monkeypatch):
    monkeypatch.setattr(index, "EXTENDED_SUPPORT_ENGINES", [])
    totals = {d["MetricName"]: d["Value"]
              for d in index.build_estate_metric_data([_summary()]) if not d["Dimensions"]}
    assert totals["AccountsScanFailed"] == 0.0


def test_history_writes_only_the_status_item():
    items = index.build_history_items([_summary(), _failed()], "2026-08-29T00:00:00Z")
    # Each scanner writes its own account's row; only the status item is written here.
    [status] = items
    assert status["AccountId"] == index.STATUS_KEY["AccountId"]
    assert status["CycleTimestamp"] == "latest"
    assert status["FailedAccounts"] == [{"accountId": "444444444444", "error": "AccessDenied"}]
    assert "ttl" not in status


def test_cycle_completed_heartbeat_is_published_last(monkeypatch):
    order = []
    cw = _FakeCw()
    monkeypatch.setattr(index, "client", lambda name: cw)
    monkeypatch.setattr(index, "publish_metrics", lambda s: order.append("metrics") or 0)
    monkeypatch.setattr(index, "load_cycle_summaries", lambda accounts, ts: [_summary()])
    monkeypatch.setattr(index, "write_history", lambda s, ts: order.append("history"))
    index.handler({"accounts": [{"accountId": "222222222222"}], "cycleTimestamp": "2026-10-13T00:00:00+00:00"}, None)
    assert order == ["metrics", "history"]
    assert cw.batches == [[{"MetricName": "ScanCycleCompleted", "Value": 1.0, "Unit": "Count"}]]


def test_no_heartbeat_when_history_write_fails(monkeypatch):
    cw = _FakeCw()
    monkeypatch.setattr(index, "client", lambda name: cw)
    monkeypatch.setattr(index, "publish_metrics", lambda s: 0)
    monkeypatch.setattr(index, "load_cycle_summaries", lambda accounts, ts: [_summary()])

    def _fail(s, ts):
        raise RuntimeError("DynamoDB unavailable")
    monkeypatch.setattr(index, "write_history", _fail)
    try:
        index.handler({"accounts": [{"accountId": "222222222222"}], "cycleTimestamp": TS}, None)
        raise AssertionError("expected the failure to propagate")
    except RuntimeError:
        pass
    assert cw.batches == []


# --- Summaries read from the history table (Distributed Map) ---------------

from common.history import build_account_history_item, history_key  # noqa: E402


class _FakeDynamo:
    """batch_get_item over a dict of items; can hold some keys back once."""

    def __init__(self, items, hold_back=()):
        self.items = items
        self.hold_back = set(hold_back)
        self.calls = []

    def batch_get_item(self, RequestItems):
        (table, req), = RequestItems.items()
        self.calls.append(req)
        assert req["ConsistentRead"] is True
        assert len(req["Keys"]) <= 100
        found, unprocessed = [], []
        for key in req["Keys"]:
            if key["AccountId"] in self.hold_back:
                self.hold_back.discard(key["AccountId"])
                unprocessed.append(key)
            elif key["AccountId"] in self.items:
                found.append(self.items[key["AccountId"]])
        out = {"Responses": {table: found}}
        if unprocessed:
            out["UnprocessedKeys"] = {table: {"Keys": unprocessed, "ConsistentRead": True}}
        return out


TS = "2026-10-13T00:00:00+00:00"


def _no_sleep(seconds):
    return None


def test_summaries_round_trip_through_the_history_item(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    summary = _summary(eol=2, outdated=1, major=3)
    db = _FakeDynamo({"222222222222": build_account_history_item(summary, TS, 99)})
    [loaded] = index.load_cycle_summaries([{"accountId": "222222222222"}], TS, db, sleep=_no_sleep)
    assert loaded == summary


def test_missing_item_is_a_failed_scan_not_a_clean_account(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    [loaded] = index.load_cycle_summaries([{"accountId": "555555555555"}], TS, _FakeDynamo({}),
                                          sleep=_no_sleep)
    assert loaded["scanFailed"] is True
    assert "No scan result recorded" in index.scan_error(loaded)


def test_catch_path_failure_item_is_read_as_the_lambda_error(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    cause = json.dumps({"errorMessage": "AccessDenied: not authorized", "errorType": "PermanentScanError"})
    item = {**history_key("444444444444", TS), "ScanFailed": True,
            "ScanErrorInfo": json.dumps({"Error": "PermanentScanError", "Cause": cause})}
    [loaded] = index.load_cycle_summaries([{"accountId": "444444444444"}], TS,
                                          _FakeDynamo({"444444444444": item}), sleep=_no_sleep)
    assert index.scan_error(loaded) == "AccessDenied: not authorized"


def test_unprocessed_keys_are_retried(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    items = {}
    for a in ("222222222222", "333333333333"):
        s = _summary()
        s["accountId"] = a
        items[a] = build_account_history_item(s, TS, 99)
    db = _FakeDynamo(items, hold_back={"333333333333"})
    loaded = index.load_cycle_summaries([{"accountId": a} for a in items], TS, db, sleep=_no_sleep)
    assert [x["accountId"] for x in loaded] == ["222222222222", "333333333333"]
    assert not any(x.get("scanFailed") for x in loaded)
    assert len(db.calls) == 2


def test_persistent_unprocessed_keys_fail_the_step(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")

    class _AlwaysBusy:
        def batch_get_item(self, RequestItems):
            (table, _req), = RequestItems.items()
            return {"Responses": {table: []}, "UnprocessedKeys": RequestItems}
    try:
        index.load_cycle_summaries([{"accountId": "222222222222"}], TS, _AlwaysBusy(), sleep=_no_sleep)
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "unprocessed" in str(e)


def test_reads_2000_accounts_in_batches_of_100_without_duplicates(monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    ids = [f"{i:012d}" for i in range(1, 2001)]
    db = _FakeDynamo({})
    loaded = index.load_cycle_summaries([{"accountId": i} for i in ids + ids[:5]], TS, db, sleep=_no_sleep)
    assert len(loaded) == 2000 and len(db.calls) == 20


def test_handler_uses_the_runs_own_account_list(monkeypatch):
    """A deploy partway through a scan can't change which accounts the run expects."""
    seen = {}

    def _load(accounts, ts):
        seen["ids"] = [a["accountId"] for a in accounts]
        return []

    def _write(s, ts):
        seen["written"] = True

    monkeypatch.setattr(index, "load_cycle_summaries", _load)
    monkeypatch.setattr(index, "publish_metrics", lambda s: 0)
    monkeypatch.setattr(index, "write_history", _write)
    monkeypatch.setattr(index, "publish_cycle_completed", lambda: None)
    index.handler({"accounts": [{"accountId": "222222222222"}], "cycleTimestamp": TS}, None)
    assert seen == {"ids": ["222222222222"], "written": True}


def test_status_item_is_capped_with_a_total_count():
    failed = [{"accountId": f"{i:012d}", "scanFailed": True, "error": "x" * 300} for i in range(2000)]
    [status] = index.build_history_items(failed, TS)
    assert len(status["FailedAccounts"]) == index.MAX_STATUS_FAILED
    assert status["FailedAccountCount"] == 2000
    assert len(json.dumps(status)) < 100 * 1024  # far under DynamoDB's 400 KB


def test_handler_returns_the_failed_scan_count(monkeypatch):
    failed = [{"accountId": f"{i:012d}", "scanFailed": True, "error": "AccessDenied"} for i in range(300)]
    monkeypatch.setattr(index, "load_cycle_summaries", lambda accounts, ts: failed)
    monkeypatch.setattr(index, "publish_metrics", lambda s: 0)
    monkeypatch.setattr(index, "write_history", lambda *a, **k: None)
    monkeypatch.setattr(index, "publish_cycle_completed", lambda: None)
    out = index.handler({"accounts": [{"accountId": f["accountId"]} for f in failed],
                         "cycleTimestamp": TS}, None)
    assert out["failedScanCount"] == 300
    assert "failedScans" not in out  # emails are sent per account, from each Map child



# --- Failure scenarios at scale --------------------------------------------------

def test_every_account_failing_at_once_still_publishes_a_small_status(monkeypatch):
    """A fleet-wide ExternalId mismatch: 2,000 failure records, the run succeeds."""
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    ids = [f"{i:012d}" for i in range(1, 2001)]
    cause = json.dumps({"errorMessage": "AccessDenied: not authorized to perform sts:AssumeRole " + "x" * 2000})
    items = {i: {**history_key(i, TS), "ScanFailed": True,
                 "ScanErrorInfo": json.dumps({"Error": "PermanentScanError", "Cause": cause})} for i in ids}
    summaries = index.load_cycle_summaries([{"accountId": i} for i in ids], TS, _FakeDynamo(items),
                                           sleep=_no_sleep)
    assert all(s["scanFailed"] for s in summaries)
    [status] = index.build_history_items(summaries, TS)
    assert status["FailedAccountCount"] == 2000 and len(status["FailedAccounts"]) == 50
    assert all(len(f["error"]) <= 300 for f in status["FailedAccounts"])
    assert len(json.dumps(status)) < 50 * 1024
    totals = {d["MetricName"]: d["Value"] for d in index.build_estate_metric_data(summaries) if not d["Dimensions"]}
    assert totals["AccountsScanFailed"] == 2000.0 and totals["EOLDatabaseInstanceCount"] == 0.0


def test_empty_cycle_publishes_zero_totals_and_a_heartbeat(monkeypatch):
    cw = _FakeCw()
    monkeypatch.setattr(index, "client", lambda name: cw)
    monkeypatch.setattr(index, "HISTORY_TABLE", "")
    out = index.handler({"accounts": [], "cycleTimestamp": TS}, None)
    assert out["accounts"] == 0 and out["failedScanCount"] == 0
    sent = [d for batch in cw.batches for d in batch]
    assert {"MetricName": "ScanCycleCompleted", "Value": 1.0, "Unit": "Count"} in sent


def test_status_item_lists_partially_scanned_accounts():
    partial = {**_summary(), "accountId": "666666666666",
               "errors": [{"region": "eu-west-1", "error": "AccessDenied"}]}
    [status] = index.build_history_items([_summary(), partial, _failed()], TS)
    assert status["PartialAccounts"] == [
        {"accountId": "666666666666", "regions": ["eu-west-1"], "error": "AccessDenied"}]
    assert status["PartialAccountCount"] == 1
    assert [f["accountId"] for f in status["FailedAccounts"]] == ["444444444444"]


def test_partial_list_is_capped_with_a_total_count():
    partial = [{**_summary(), "accountId": f"{i:012d}", "errors": [{"region": "eu-west-1", "error": "x"}]}
               for i in range(2000)]
    [status] = index.build_history_items(partial, TS)
    assert len(status["PartialAccounts"]) == index.MAX_STATUS_FAILED
    assert status["PartialAccountCount"] == 2000

