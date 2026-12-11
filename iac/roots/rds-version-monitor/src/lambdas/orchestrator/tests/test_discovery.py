"""
Date: August 29, 2026
Summary: Tests for orchestrator account loading from the bundled accounts.json
    (generated from cdk.json): keeps cdk.json order, dedups, skips invalid IDs,
    passes regions through, and fails closed when the file is
    missing or empty. Also covers Email Subscribed, computed once per scan.
Inputs: None.
Outputs: pytest test results.
"""

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

import index


def _write_accounts(tmp_path, accounts):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": accounts}))
    return str(path)


def test_parse_keeps_cdk_json_order():
    data = {"accounts": [{"accountId": "333333333333"}, {"accountId": "222222222222"}]}
    assert [a["accountId"] for a in index.parse_target_accounts(data)] == [
        "333333333333", "222222222222"]


def test_parse_skips_invalid_and_dedups():
    data = {"accounts": [
        {"accountId": "222222222222"},
        {"accountId": "*"},
        {"accountId": "12345"},
        {},
        {"accountId": "222222222222", "regions": ["us-west-2"]},
    ]}
    assert index.parse_target_accounts(data) == [{"accountId": "222222222222"}]


def test_parse_passes_regions_through():
    data = {"accounts": [
        {"accountId": "222222222222", "regions": ["us-east-1", "eu-west-1"]},
        {"accountId": "333333333333", "regions": []},
    ]}
    assert index.parse_target_accounts(data) == [
        {"accountId": "222222222222", "regions": ["us-east-1", "eu-west-1"]},
        {"accountId": "333333333333"},
    ]


@given(st.lists(st.integers(min_value=10**11, max_value=10**12 - 1), max_size=15))
def test_only_valid_unique_in_order(account_ints):
    """Output is unique, valid 12-digit IDs, in first-seen order."""
    ids = [str(a) for a in account_ints]
    out = [a["accountId"] for a in
           index.parse_target_accounts({"accounts": [{"accountId": i} for i in ids]})]
    assert out == list(dict.fromkeys(ids))
    assert all(len(a) == 12 and a.isdigit() for a in out)


def test_load_reads_the_file(tmp_path):
    path = _write_accounts(tmp_path, [{"accountId": "222222222222"}])
    assert index.load_target_accounts(path) == [{"accountId": "222222222222"}]


def test_missing_file_fails_the_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ACCOUNTS_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(OSError):
        index.handler({}, None)


def test_empty_account_list_fails_the_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(tmp_path, []))
    with pytest.raises(RuntimeError, match="No target accounts"):
        index.handler({}, None)


def test_handler_builds_map_items(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(tmp_path, [
        {"accountId": "222222222222", "regions": ["us-west-2"]},
        {"accountId": "333333333333"},
    ]))
    monkeypatch.setattr(index, "TOPIC_ARNS", [])
    out = index.handler({}, None)
    # Only the account ID and Email Subscribed: the scanner reads its role
    # name, ExternalId and regions from its own config, keeping the list small.
    assert out["targetAccounts"] == [
        {"accountId": "222222222222", "emailSubscribed": False},
        {"accountId": "333333333333", "emailSubscribed": False},
    ]
    assert out["skipped"] is False
    assert out["historyTtl"] > 0 and out["cycleTimestamp"]


def test_map_items_stay_small_at_2000_accounts(tmp_path, monkeypatch):
    accounts = [{"accountId": f"{i:012d}", "regions": ["us-east-1", "us-west-2"]} for i in range(1, 2001)]
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(tmp_path, accounts))
    monkeypatch.setattr(index, "TOPIC_ARNS", [])
    out = index.handler({}, None)
    size = len(json.dumps(out, separators=(",", ":")))
    assert size < 120 * 1024, size  # Step Functions allows 256 KiB per state


# --- Run lock --------------------------------------------------------------

class _LockTable:
    """A one-item fake of the conditional PutItem the lock relies on."""

    def __init__(self, item=None):
        self.item = item

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues, ReturnValuesOnConditionCheckFailure):
        from botocore.exceptions import ClientError
        now, me = ExpressionAttributeValues[":now"], ExpressionAttributeValues[":me"]
        held = self.item
        if held is None or held["ExpiresAt"] < now or held["ExecutionArn"] == me:
            self.item = Item
            return {}
        raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"},
                           "Item": {"ExecutionArn": {"S": held["ExecutionArn"]},
                                    "ExpiresAt": {"N": str(held["ExpiresAt"])}}}, "PutItem")


def test_lock_is_taken_when_free():
    table = _LockTable()
    assert index.acquire_run_lock("arn:exec:1", 1000, table) is None
    assert table.item["ExecutionArn"] == "arn:exec:1"
    assert table.item["ExpiresAt"] == 1000 + index.RUN_TIMEOUT_SECONDS
    assert table.item["AccountId"] == "_run_lock"


def test_second_run_is_refused_while_the_first_holds_the_lock():
    table = _LockTable({"ExecutionArn": "arn:exec:1", "ExpiresAt": 5000})
    holder = index.acquire_run_lock("arn:exec:2", 1000, table)
    assert index._attr(holder["ExecutionArn"]) == "arn:exec:1"
    assert table.item["ExecutionArn"] == "arn:exec:1"


def test_expired_lock_is_taken_over():
    table = _LockTable({"ExecutionArn": "arn:exec:dead", "ExpiresAt": 999})
    assert index.acquire_run_lock("arn:exec:2", 1000, table) is None
    assert table.item["ExecutionArn"] == "arn:exec:2"


def test_retried_step_of_the_same_run_keeps_its_lock():
    table = _LockTable({"ExecutionArn": "arn:exec:1", "ExpiresAt": 5000})
    assert index.acquire_run_lock("arn:exec:1", 1000, table) is None


def test_handler_skips_cleanly_when_another_run_is_going(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "HISTORY_TABLE", "history")
    monkeypatch.setattr(index, "acquire_run_lock",
                        lambda e, n: {"ExecutionArn": "arn:exec:1", "ExpiresAt": 5000})
    monkeypatch.setattr(index, "load_target_accounts",
                        lambda: (_ for _ in ()).throw(AssertionError("must not scan")))
    out = index.handler({"executionId": "arn:exec:2"}, None)
    assert out["skipped"] is True and "arn:exec:1" in out["reason"]


def test_lock_errors_other_than_the_condition_propagate():
    from botocore.exceptions import ClientError

    class _Broken:
        def put_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                         "Message": "x"}}, "PutItem")
    try:
        index.acquire_run_lock("arn:exec:1", 1000, _Broken())
        raise AssertionError("expected ClientError")
    except ClientError:
        pass


# --- Email Subscribed, computed once per scan -----------------------------------

from common import subscriptions  # noqa: E402


class _FakeSns:
    """One confirmed subscription covering 111111111111, one pending."""

    def get_paginator(self, _op):
        class _P:
            def paginate(self, TopicArn):
                return [{"Subscriptions": [
                    {"Protocol": "email", "SubscriptionArn": "arn:aws:sns:us-east-1:1:t:abc"},
                    {"Protocol": "email", "SubscriptionArn": "PendingConfirmation"},
                ]}]
        return _P()

    def get_subscription_attributes(self, SubscriptionArn):
        assert SubscriptionArn == "arn:aws:sns:us-east-1:1:t:abc", "pending subs must be skipped"
        return {"Attributes": {"FilterPolicy": '{"accountId": ["111111111111"]}'}}


def test_filter_policy_parsing():
    assert subscriptions.accounts_from_filter_policy('{"accountId": ["1", "2"]}') == {"1", "2"}
    assert subscriptions.accounts_from_filter_policy(None) == {subscriptions.ALL_ACCOUNTS}
    assert subscriptions.accounts_from_filter_policy("not json") == set()


def test_subscribed_accounts_counts_confirmed_only():
    assert subscriptions.subscribed_accounts(_FakeSns(), "arn:t") == {"111111111111"}


def test_handler_marks_each_target_email_subscribed(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(
        tmp_path, [{"accountId": "111111111111"}, {"accountId": "222222222222"}]))
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t"])
    monkeypatch.setattr(index, "client", lambda name: _FakeSns())
    out = index.handler({}, None)
    flags = {t["accountId"]: t["emailSubscribed"] for t in out["targetAccounts"]}
    assert flags == {"111111111111": True, "222222222222": False}


def test_subscription_lookup_failure_does_not_fail_the_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(
        tmp_path, [{"accountId": "111111111111"}]))
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t"])

    def boom(name):
        raise RuntimeError("throttled")
    monkeypatch.setattr(index, "client", boom)
    out = index.handler({}, None)
    assert out["targetAccounts"][0]["emailSubscribed"] is False


# --- Setup checks: leftover alarm stacks, lookup failures ---------------------

class _FakeCfn:
    def __init__(self, names):
        self.names = names

    def get_paginator(self, _op):
        names = self.names

        class _P:
            def paginate(self, StackStatusFilter):
                assert "DELETE_COMPLETE" not in StackStatusFilter
                return [{"StackSummaries": [{"StackName": n} for n in names]}]
        return _P()


def test_leftover_alarm_stacks_are_counted(monkeypatch):
    monkeypatch.setattr(index, "STACK_PREFIX", "app-dev")
    monkeypatch.setattr(index, "EXPECTED_ALARM_STACKS", 2)
    cfn = _FakeCfn(["app-dev-Alarms-001", "app-dev-Alarms-002", "app-dev-Alarms-003",
                    "app-dev-Alarms-004", "app-dev-Compute", "app-prod-Alarms-009", "app-dev-Alarms-x"])
    assert index.leftover_alarm_stacks(cfn) == 2


def test_leftover_check_is_off_without_a_prefix(monkeypatch):
    monkeypatch.setattr(index, "STACK_PREFIX", "")
    assert index.leftover_alarm_stacks(_FakeCfn(["x-Alarms-009"])) == 0


def test_handler_reports_setup_checks(tmp_path, monkeypatch):
    reported = []
    monkeypatch.setattr(index, "ACCOUNTS_FILE", _write_accounts(tmp_path, [{"accountId": "111111111111"}]))
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t"])
    monkeypatch.setattr(index, "client", lambda name: (_ for _ in ()).throw(RuntimeError("throttled")))
    monkeypatch.setattr(index, "leftover_alarm_stacks", lambda: 1)
    monkeypatch.setattr(index, "publish_setup_checks", lambda leftover, failed: reported.append((leftover, failed)))
    out = index.handler({}, None)
    assert out["targetAccounts"][0]["emailSubscribed"] is False  # the scan still runs
    assert reported == [(1, True)]


def test_subscribed_accounts_reads_every_topic():
    class _TwoTopics(_FakeSns):
        def get_paginator(self, _op):
            class _P:
                def paginate(self, TopicArn):
                    arn = f"{TopicArn}:sub"
                    return [{"Subscriptions": [{"Protocol": "email", "SubscriptionArn": arn}]}]
            return _P()

        def get_subscription_attributes(self, SubscriptionArn):
            account = "111111111111" if SubscriptionArn.startswith("arn:t1") else "222222222222"
            return {"Attributes": {"FilterPolicy": json.dumps({"accountId": [account]})}}
    assert subscriptions.subscribed_accounts(_TwoTopics(), ["arn:t1", "arn:t2"]) == {"111111111111", "222222222222"}
