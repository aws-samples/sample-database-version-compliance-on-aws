"""
Date: October 13, 2026
Summary: Tests for the removed-account cleanup: deletes only accounts no
    longer in cdk.json, fails closed without a usable accounts.json, stops on
    mass deletion, skips internal keys, reads only key attributes, and is safe
    to rerun.
Inputs: None.
Outputs: pytest test results.
"""
import json

import index  # account_cleanup


class _FakeTable:
    """An in-memory table keyed by (AccountId, ResourceId)."""

    def __init__(self, rows):
        self.rows = {(r["AccountId"], r["ResourceId"]): dict(r) for r in rows}
        self.requests = []

    def _check_projection(self, kwargs):
        # The IAM policy only allows reading the key attributes, with Select sent.
        assert kwargs["Select"] == "SPECIFIC_ATTRIBUTES"
        assert set(kwargs["ExpressionAttributeNames"].values()) == {"AccountId", "ResourceId"}

    def scan(self, **kwargs):
        self._check_projection(kwargs)
        self.requests.append(("scan", kwargs))
        n, total = kwargs["Segment"], kwargs["TotalSegments"]
        keys = sorted(self.rows)
        items = [{"AccountId": a, "ResourceId": r} for i, (a, r) in enumerate(keys) if i % total == n]
        return {"Items": items}

    def query(self, **kwargs):
        self._check_projection(kwargs)
        account = kwargs["ExpressionAttributeValues"][":a"]
        return {"Items": [{"AccountId": a, "ResourceId": r} for (a, r) in self.rows if a == account]}

    def delete_item(self, Key):
        assert set(Key) == {"AccountId", "ResourceId"}
        self.rows.pop((Key["AccountId"], Key["ResourceId"]), None)
        return {}


def _rows(account, n, prefix="arn:db"):
    return [{"AccountId": account, "ResourceId": f"{prefix}:{account}:{i}"} for i in range(n)]


def test_deletes_only_accounts_no_longer_in_cdk_json():
    compliance = _FakeTable(_rows("111111111111", 3) + _rows("222222222222", 2))
    ack = _FakeTable(_rows("222222222222", 1, "arn:cluster") + _rows("111111111111", 1, "arn:cluster"))
    out = index.cleanup({"111111111111"}, [("c", compliance), ("a", ack)])
    assert out == {"removedAccounts": ["222222222222"], "deletedRows": 3, "blocked": False}
    assert {a for a, _ in compliance.rows} == {"111111111111"}
    assert {a for a, _ in ack.rows} == {"111111111111"}


def test_nothing_to_do_when_dynamodb_matches_cdk_json():
    compliance = _FakeTable(_rows("111111111111", 2))
    assert index.cleanup({"111111111111", "333333333333"}, [("c", compliance)])["removedAccounts"] == []
    assert len(compliance.rows) == 2


def test_internal_keys_are_never_treated_as_accounts():
    compliance = _FakeTable(_rows("111111111111", 1) + [{"AccountId": "_scan_status", "ResourceId": "x"}])
    out = index.cleanup({"111111111111"}, [("c", compliance)])
    assert out["removedAccounts"] == [] and ("_scan_status", "x") in compliance.rows


def test_mass_deletion_is_blocked_and_deletes_nothing():
    rows = [r for i in range(10) for r in _rows(f"{i:012d}", 1)]
    compliance = _FakeTable(rows)
    out = index.cleanup({"000000000000", "000000000001", "000000000002"}, [("c", compliance)], max_percent=20)
    assert out["blocked"] is True and "cleanupMaxRemovedPercent" in out["reason"]
    assert len(compliance.rows) == 10


def test_small_removals_are_never_blocked():
    compliance = _FakeTable(_rows("111111111111", 1) + _rows("222222222222", 1))
    out = index.cleanup({"111111111111"}, [("c", compliance)], max_percent=20)  # 1 of 2 = 50%
    assert out["blocked"] is False and out["removedAccounts"] == ["222222222222"]


def test_mass_deletion_threshold_boundaries():
    present = {f"{i:012d}" for i in range(100)}
    six = {f"{i:012d}" for i in range(6)}
    assert index.check_mass_deletion(six, present, 20) is None             # 6% of the estate
    many = {f"{i:012d}" for i in range(21)}
    assert index.check_mass_deletion(many, present, 20) is not None        # 21% > 20%
    assert index.check_mass_deletion({f"{i:012d}" for i in range(20)}, present, 20) is None  # exactly 20%


def test_rerun_after_a_partial_delete_finishes_cleanly():
    compliance = _FakeTable(_rows("111111111111", 1) + _rows("222222222222", 4))
    compliance.rows.pop(("222222222222", "arn:db:222222222222:0"))  # half-finished earlier run
    out = index.cleanup({"111111111111"}, [("c", compliance)])
    assert out["deletedRows"] == 3 and {a for a, _ in compliance.rows} == {"111111111111"}


def test_missing_or_empty_accounts_json_deletes_nothing(tmp_path, monkeypatch):
    metrics = []
    monkeypatch.setattr(index, "publish_outcome", lambda blocked, failed: metrics.append((blocked, failed)))
    monkeypatch.setattr(index, "_tables", lambda: (_ for _ in ()).throw(AssertionError("must not touch tables")))
    monkeypatch.setattr(index, "ACCOUNTS_FILE", str(tmp_path / "missing.json"))
    out = index.handler({}, None)
    assert out["blocked"] is True and out["deletedRows"] == 0
    empty = tmp_path / "accounts.json"
    empty.write_text(json.dumps({"accounts": []}))
    monkeypatch.setattr(index, "ACCOUNTS_FILE", str(empty))
    assert index.handler({}, None)["blocked"] is True
    assert metrics == [(True, False), (True, False)]


def test_unexpected_errors_are_reported_without_failing_the_scan(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": [{"accountId": "111111111111"}]}))
    metrics = []
    monkeypatch.setattr(index, "ACCOUNTS_FILE", str(path))
    monkeypatch.setattr(index, "publish_outcome", lambda blocked, failed: metrics.append((blocked, failed)))

    def _boom():
        raise RuntimeError("DynamoDB throttled")
    monkeypatch.setattr(index, "_tables", _boom)
    out = index.handler({}, None)
    assert out["failed"] is True and metrics == [(False, True)]


def test_handler_removes_unlisted_accounts(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": [{"accountId": "111111111111"}]}))
    metrics = []
    compliance = _FakeTable(_rows("111111111111", 1) + _rows("222222222222", 2))
    monkeypatch.setattr(index, "ACCOUNTS_FILE", str(path))
    monkeypatch.setattr(index, "_tables", lambda: [("c", compliance)])
    monkeypatch.setattr(index, "publish_outcome", lambda blocked, failed: metrics.append((blocked, failed)))
    out = index.handler({}, None)
    assert out["removedAccounts"] == ["222222222222"] and metrics == [(False, False)]


def test_metrics_shape(monkeypatch):
    calls = []

    class _Cw:
        def put_metric_data(self, **kwargs):
            calls.append(kwargs)
    monkeypatch.setattr(index, "client", lambda name: _Cw())
    index.publish_outcome(blocked=False, failed=False)
    [call] = calls
    assert call["Namespace"] == "RDS/VersionCompliance"
    assert {d["MetricName"]: d["Value"] for d in call["MetricData"]} == {
        "CleanupBlocked": 0.0, "CleanupFailed": 0.0}
