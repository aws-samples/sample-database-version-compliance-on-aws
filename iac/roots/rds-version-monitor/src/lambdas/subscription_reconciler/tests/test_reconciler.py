"""
Date: October 13, 2026
Summary: Tests for the subscription reconciler against an in-memory SNS:
    adopting existing subscriptions without re-subscribing (the migration),
    adding, removing and changing owners, mid-list edits that leave other
    owners untouched, expired subscriptions, duplicates, retired topics, the
    per-topic and pending limits, continuation across calls, and Delete.
Inputs: None.
Outputs: pytest test results.
"""
import json

import pytest

import index  # subscription_reconciler

T1 = "arn:aws:sns:us-east-1:111111111111:app-alerts"
T2 = "arn:aws:sns:us-east-1:111111111111:app-alerts-002"
T3 = "arn:aws:sns:us-east-1:111111111111:app-alerts-003"


class FakeSns:
    """Topics with email subscriptions; new subscriptions start pending."""

    def __init__(self):
        self.subs = {}  # arn -> {topic, email, pending, filter}
        self.next_id = 0
        self.calls = []

    def add(self, topic, email, accounts=None, pending=False, protocol="email"):
        self.next_id += 1
        arn = f"{topic}:sub{self.next_id}"
        self.subs[arn] = {"topic": topic, "email": email, "pending": pending, "protocol": protocol,
                          "filter": json.dumps({"accountId": sorted(accounts)}) if accounts else None}
        return arn

    def confirm_all(self):
        for s in self.subs.values():
            s["pending"] = False

    def get_paginator(self, _op):
        sns = self

        class _P:
            def paginate(self, TopicArn):
                return [{"Subscriptions": [
                    {"Protocol": s["protocol"], "Endpoint": s["email"],
                     "SubscriptionArn": "PendingConfirmation" if s["pending"] else arn}
                    for arn, s in sns.subs.items() if s["topic"] == TopicArn]}]
        return _P()

    def get_subscription_attributes(self, SubscriptionArn):
        f = self.subs[SubscriptionArn]["filter"]
        return {"Attributes": {"FilterPolicy": f} if f else {}}

    def subscribe(self, TopicArn, Protocol, Endpoint, Attributes, ReturnSubscriptionArn):
        self.calls.append(("subscribe", TopicArn, Endpoint))
        for arn, s in self.subs.items():
            if s["topic"] == TopicArn and s["email"] == Endpoint:
                return {"SubscriptionArn": arn}  # SNS returns the existing one
        self.next_id += 1
        arn = f"{TopicArn}:sub{self.next_id}"
        self.subs[arn] = {"topic": TopicArn, "email": Endpoint, "pending": True, "protocol": "email",
                          "filter": Attributes["FilterPolicy"]}
        return {"SubscriptionArn": arn}

    def set_subscription_attributes(self, SubscriptionArn, AttributeName, AttributeValue):
        self.calls.append(("set_filter", SubscriptionArn))
        self.subs[SubscriptionArn]["filter"] = AttributeValue

    def unsubscribe(self, SubscriptionArn):
        self.calls.append(("unsubscribe", SubscriptionArn))
        del self.subs[SubscriptionArn]

    def emails(self, topic=None):
        return sorted(s["email"] for s in self.subs.values()
                      if s["protocol"] == "email" and (topic is None or s["topic"] == topic))


def _owners(tmp_path, owners):
    path = tmp_path / "owners.json"
    path.write_text(json.dumps({"owners": [{"email": e, "accounts": a} for e, a in owners.items()]}))
    return str(path)


def _run(sns, topics, path, max_calls=5):
    """Call reconcile until it reports nothing left, like isComplete."""
    for _ in range(max_calls):
        if index.reconcile(topics, path, sns):
            return
    raise AssertionError("reconcile never finished")


def test_existing_subscriptions_are_adopted_without_resubscribing(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"])
    sns.add(T1, "b@example.com", ["222222222222"])
    path = _owners(tmp_path, {"a@example.com": ["111111111111"], "b@example.com": ["222222222222"]})
    _run(sns, [T1], path)
    assert sns.calls == []  # nothing to change, nobody re-confirms


def test_new_owner_is_subscribed_once_and_left_pending(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"])
    path = _owners(tmp_path, {"a@example.com": ["111111111111"], "new@example.com": ["222222222222"]})
    _run(sns, [T1], path)
    assert sns.calls == [("subscribe", T1, "new@example.com")]
    _run(sns, [T1], path)  # the next deploy doesn't send another confirmation
    assert len([c for c in sns.calls if c[0] == "subscribe"]) == 1


def test_removed_owner_is_unsubscribed_and_others_untouched(tmp_path):
    sns = FakeSns()
    for e in ("a", "b", "c"):
        sns.add(T1, f"{e}@example.com", ["111111111111"])
    path = _owners(tmp_path, {"a@example.com": ["111111111111"], "c@example.com": ["111111111111"]})
    _run(sns, [T1], path)
    assert sns.emails() == ["a@example.com", "c@example.com"]
    assert [c[0] for c in sns.calls] == ["unsubscribe"]


def test_changing_an_owners_accounts_updates_the_filter_in_place(tmp_path):
    sns = FakeSns()
    arn = sns.add(T1, "a@example.com", ["111111111111"])
    path = _owners(tmp_path, {"a@example.com": ["111111111111", "333333333333"]})
    _run(sns, [T1], path)
    assert sns.calls == [("set_filter", arn)]
    assert json.loads(sns.subs[arn]["filter"]) == {"accountId": ["111111111111", "333333333333"]}
    assert sns.subs[arn]["pending"] is False  # still confirmed


def test_removing_an_owner_mid_list_moves_nobody(tmp_path):
    """Owners stay on their topic; only the removed email changes."""
    sns = FakeSns()
    owners = {f"o{i:03d}@example.com": ["111111111111"] for i in range(300)}
    for i, e in enumerate(sorted(owners)):
        sns.add(T1 if i < 180 else T2, e, ["111111111111"])
    del owners["o010@example.com"]
    _run(sns, [T1, T2], _owners(tmp_path, owners))
    assert [c[0] for c in sns.calls] == ["unsubscribe"]
    assert len(sns.emails(T1)) == 179 and len(sns.emails(T2)) == 120


def test_expired_unconfirmed_subscription_is_sent_again(tmp_path):
    sns = FakeSns()  # SNS already deleted the unconfirmed subscription
    _run(sns, [T1], _owners(tmp_path, {"a@example.com": ["111111111111"]}))
    assert sns.calls == [("subscribe", T1, "a@example.com")]


def test_pending_subscriptions_are_not_resent_or_removed(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"], pending=True)
    sns.add(T1, "gone@example.com", ["111111111111"], pending=True)
    _run(sns, [T1], _owners(tmp_path, {"a@example.com": ["111111111111"]}))
    assert sns.calls == []  # pending ones can't be unsubscribed; SNS expires them


def test_duplicate_across_topics_keeps_the_confirmed_one(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"], pending=True)
    keep = sns.add(T2, "a@example.com", ["111111111111"])
    dup = sns.add(T1, "b@example.com", ["111111111111"])
    other = sns.add(T2, "b@example.com", ["111111111111"])
    _run(sns, [T1, T2], _owners(tmp_path, {"a@example.com": ["111111111111"], "b@example.com": ["111111111111"]}))
    assert keep in sns.subs
    assert dup in sns.subs and other not in sns.subs  # both confirmed: the first topic's is kept


def test_new_owners_fill_the_emptiest_topic(tmp_path):
    sns = FakeSns()
    for i in range(5):
        sns.add(T1, f"a{i}@example.com", ["111111111111"])
    owners = {f"a{i}@example.com": ["111111111111"] for i in range(5)}
    owners.update({f"n{i}@example.com": ["111111111111"] for i in range(4)})
    _run(sns, [T1, T2], _owners(tmp_path, owners))
    assert len(sns.emails(T2)) == 4 and len(sns.emails(T1)) == 5


def test_owners_on_a_retired_topic_are_moved_to_a_current_one(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"])
    sns.add(T3, "c@example.com", ["111111111111"])  # T3 is no longer in the topic list
    _run(sns, [T1, T2], _owners(tmp_path, {"a@example.com": ["111111111111"], "c@example.com": ["111111111111"]}))
    assert ("subscribe", T2, "c@example.com") in sns.calls


def test_other_protocols_are_left_alone(tmp_path):
    sns = FakeSns()
    sns.add(T1, "arn:aws:sqs:us-east-1:111111111111:q", protocol="sqs")
    _run(sns, [T1], _owners(tmp_path, {}))
    assert sns.calls == []


def test_full_topics_fail_the_deploy_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "MAX_PER_TOPIC", 2)
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["111111111111"])
    sns.add(T1, "b@example.com", ["111111111111"])
    owners = {"a@example.com": ["1"], "b@example.com": ["1"], "c@example.com": ["1"]}
    with pytest.raises(index.ReconcileError, match="already has 2 subscriptions"):
        index.reconcile([T1], _owners(tmp_path, owners), sns)


def test_pending_quota_fails_the_deploy_before_subscribing(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "MAX_PENDING", 3)
    sns = FakeSns()
    sns.add(T1, "p@example.com", ["1"], pending=True)
    owners = {f"n{i}@example.com": ["1"] for i in range(3)}
    owners["p@example.com"] = ["1"]
    with pytest.raises(index.ReconcileError, match="pending subscriptions"):
        index.reconcile([T1], _owners(tmp_path, owners), sns)
    assert sns.calls == []


def test_work_continues_across_calls_when_time_runs_short(tmp_path):
    sns = FakeSns()
    owners = {f"n{i}@example.com": ["1"] for i in range(20)}
    path = _owners(tmp_path, owners)
    budget = iter([10 ** 9] * 5 + [0] * 100)
    assert index.reconcile([T1], path, sns, time_left_ms=lambda: next(budget)) is False
    assert 0 < len(sns.emails()) < 20
    _run(sns, [T1], path)
    assert len(sns.emails()) == 20


def test_failed_actions_fail_the_deploy(tmp_path):
    class _Broken(FakeSns):
        def subscribe(self, **kwargs):
            raise RuntimeError("throttled")
    with pytest.raises(index.ReconcileError, match="throttled"):
        index.reconcile([T1], _owners(tmp_path, {"a@example.com": ["1"]}), _Broken())


def test_emails_are_matched_case_insensitively(tmp_path):
    sns = FakeSns()
    sns.add(T1, "a@example.com", ["1"])
    _run(sns, [T1], _owners(tmp_path, {"A@Example.com": ["1"]}))
    assert sns.calls == []


def test_delete_does_nothing_and_physical_id_is_stable():
    assert index.is_complete({"RequestType": "Delete"}, None) == {"IsComplete": True}
    assert index.on_event({"RequestType": "Create"}, None) == {"PhysicalResourceId": index.PHYSICAL_ID}
    assert index.on_event({"RequestType": "Update", "PhysicalResourceId": "x"}, None) == {"PhysicalResourceId": "x"}


def test_missing_owners_file_fails_the_deploy(tmp_path):
    with pytest.raises(index.ReconcileError, match="owners.json"):
        index.reconcile([T1], str(tmp_path / "missing.json"), FakeSns())


def test_mask_email_keeps_only_the_first_letter_and_domain():
    assert index.mask_email("jane.doe@example.com") == "j***@example.com"
    assert index.mask_email("not-an-email") == "***"


def test_logs_and_errors_never_contain_full_addresses(caplog):
    class _Sns:
        def subscribe(self, **k):
            raise RuntimeError("throttled")
    actions = [("subscribe", {"topic": "t", "email": "jane.doe@example.com", "policy": {}})]
    applied, errors = index.apply(_Sns(), actions, lambda: 10 ** 9)
    assert applied == 0 and errors == ["subscribe j***@example.com: throttled"]
    assert "jane.doe" not in caplog.text


# --- Mass-unsubscribe guard and rollback safety -------------------------------

def _confirmed_owners(sns, n):
    owners = {f"o{i}@example.com": [f"{i:012d}"] for i in range(n)}
    for email, accounts in owners.items():
        sns.add(T1, email, accounts)
    return owners


def test_bulk_unsubscribe_is_refused_before_anything_changes(tmp_path):
    sns = FakeSns()
    owners = _confirmed_owners(sns, 10)
    keep = dict(list(owners.items())[:4])  # 6 of 10 removed: over 5 and over 20%
    with pytest.raises(index.ReconcileError, match="subscriptionMaxRemovedPercent"):
        index.reconcile([T1], _owners(tmp_path, {**keep, "new@example.com": ["999999999999"]}), sns)
    assert sns.calls == [] and len(sns.emails()) == 10


def test_small_or_allowed_removals_go_ahead(tmp_path):
    sns = FakeSns()
    owners = _confirmed_owners(sns, 10)
    keep = dict(list(owners.items())[:5])  # 5 removed: at the floor, never blocked
    _run(sns, [T1], _owners(tmp_path, keep))
    assert len(sns.emails()) == 5
    assert index.plan({}, {T1: [{"email": "a@example.com", "arn": "x", "pending": False}] * 1}, [T1],
                      max_removed_percent=20)  # one owner can always be removed


def test_raising_the_limit_allows_a_deliberate_bulk_removal():
    actual = {T1: [{"email": f"o{i}@example.com", "arn": f"{T1}:s{i}", "pending": False,
                    "filter": {"accountId": [f"{i:012d}"]}} for i in range(10)]}
    actions = index.plan({}, actual, [T1], max_removed_percent=100)
    assert sum(1 for a, _ in actions if a == "unsubscribe") == 10


def test_request_for_a_different_owners_list_changes_nothing(tmp_path, monkeypatch):
    path = _owners(tmp_path, {"a@example.com": ["111111111111"]})
    monkeypatch.setattr(index, "OWNERS_FILE", path)
    monkeypatch.setattr(index, "reconcile", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no work")))
    event = {"RequestType": "Update", "ResourceProperties": {"TopicArns": [T1], "OwnersHash": "stale"}}
    assert index.is_complete(event, None) == {"IsComplete": True}


def _update_event(path, topics, old_topics):
    return {"RequestType": "Update",
            "ResourceProperties": {"TopicArns": topics, "OwnersHash": index.owners_hash(path)},
            "OldResourceProperties": {"TopicArns": old_topics}}


def test_deleting_an_alerts_topic_is_refused_before_anything_changes(tmp_path, monkeypatch):
    path = _owners(tmp_path, {"a@example.com": ["111111111111"]})
    monkeypatch.setattr(index, "OWNERS_FILE", path)
    monkeypatch.setattr(index, "reconcile", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no work")))
    with pytest.raises(index.ReconcileError, match=r"delete alerts topic\(s\) app-alerts-002.*100"):
        index.is_complete(_update_event(path, [T1], [T1, T2]), None)


def test_deleting_an_alerts_topic_goes_ahead_at_100_percent(tmp_path, monkeypatch):
    path = _owners(tmp_path, {"a@example.com": ["111111111111"]})
    monkeypatch.setattr(index, "OWNERS_FILE", path)
    monkeypatch.setattr(index, "MAX_REMOVED_PERCENT", 100)
    calls = []
    monkeypatch.setattr(index, "reconcile", lambda topics, time_left_ms: calls.append(topics) or True)
    assert index.is_complete(_update_event(path, [T1], [T1, T2]), None) == {"IsComplete": True}
    assert calls == [[T1]]


def test_adding_an_alerts_topic_goes_ahead(tmp_path, monkeypatch):
    path = _owners(tmp_path, {"a@example.com": ["111111111111"]})
    monkeypatch.setattr(index, "OWNERS_FILE", path)
    calls = []
    monkeypatch.setattr(index, "reconcile", lambda topics, time_left_ms: calls.append(topics) or True)
    assert index.is_complete(_update_event(path, [T1, T2], [T1]), None) == {"IsComplete": True}
    assert calls == [[T1, T2]]


def test_matching_owners_hash_reconciles(tmp_path, monkeypatch):
    path = _owners(tmp_path, {"a@example.com": ["111111111111"]})
    monkeypatch.setattr(index, "OWNERS_FILE", path)
    calls = []
    monkeypatch.setattr(index, "reconcile", lambda topics, time_left_ms: calls.append(topics) or True)
    event = {"RequestType": "Update", "ResourceProperties": {"TopicArns": [T1], "OwnersHash": index.owners_hash(path)}}
    assert index.is_complete(event, None) == {"IsComplete": True} and calls == [[T1]]
