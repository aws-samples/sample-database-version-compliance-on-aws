"""
Date: August 29, 2026
Summary: Tests for notification handler + chat formatter pure logic: message
    build/serialization round-trip, suppression predicate monotonic in
    date, and example suppression/format cases.
Inputs: None.
Outputs: pytest test results.
"""

import json
import pytest
from datetime import date, timedelta

from hypothesis import given
from hypothesis import strategies as st

import index  # notification_handler


def _rec(resource_id, eol="false", outdated="true", major_outdated="false"):
    return {
        "AccountId": "222222222222",
        "ResourceId": resource_id,
        "Engine": "postgres",
        "EngineVersion": "12.4",
        "LatestMinorUpgrade": "12.19",
        "LatestMajorUpgrade": "16.4",
        "IsEOL": eol,
        "IsOutdatedMinor": outdated,
        "IsMajorOutdated": major_outdated,
        "Region": "us-east-1",
    }


def test_build_message_lists_findings():
    msg = index.build_message("222222222222", [_rec("db1", eol="true", outdated="false"),
                                                _rec("db2")])
    assert msg["accountId"] == "222222222222"
    assert msg["eolCount"] == 1
    assert msg["outdatedMinorCount"] == 1
    assert len(msg["details"]) == 2


def test_build_message_includes_major_only_databases():
    """A database whose only problem is an outdated major version is listed, so
       an account alarming only on major versions still gets a useful email."""
    msg = index.build_message("222222222222",
                              [_rec("db-major", outdated="false", major_outdated="true")])
    assert msg["outdatedMajorCount"] == 1
    assert len(msg["details"]) == 1
    assert "[outdated-major]" in msg["text"]


def test_build_message_lists_each_database_once():
    """A database that is EOL and also outdated on minor and major is listed
       once (as EOL) but still counts in every category."""
    msg = index.build_message("222222222222",
                              [_rec("db-all", eol="true", outdated="true", major_outdated="true")])
    assert len(msg["details"]) == 1
    assert msg["text"].count("db-all") == 1
    assert "[EOL]" in msg["text"]
    assert (msg["eolCount"], msg["outdatedMinorCount"], msg["outdatedMajorCount"]) == (1, 1, 1)


def test_recommendation_uses_real_fields_not_removed_field():
    # Regression: the record never had a "RecommendedVersion" field (reading it
    # always returned None). _recommendation must derive targets from
    # LatestMinorUpgrade / LatestMajorUpgrade instead.
    minor_only = _rec("db1", outdated="true", major_outdated="false")
    rec = index._recommendation(minor_only)
    assert rec["recommended"] == "12.19"
    assert rec["majorAvailable"] == ""

    major_outdated = _rec("db2", outdated="false", major_outdated="true")
    rec = index._recommendation(major_outdated)
    assert rec["recommended"] == "12.19"   # no minor debt, but a minor target still exists
    assert rec["majorAvailable"] == "16.4"


def test_recommendation_prefers_minor_upgrade_when_behind_on_both():
    # Minor is the primary, low-risk recommendation even when also behind on
    # major; the major upgrade is called out separately, not hidden.
    both = _rec("db3", outdated="true", major_outdated="true")
    rec = index._recommendation(both)
    assert rec["recommended"] == "12.19"     # minor upgrade first (no breaking changes)
    assert rec["majorAvailable"] == "16.4"   # major surfaced as a separate callout


def test_up_to_date_minor_label_falls_back_to_major_target():
    # On the newest 13.x minor, but a major upgrade is available.
    r = dict(_rec("orders-db", outdated="false", major_outdated="true"),
             LatestMinorUpgrade="Up to Date Minor", LatestMajorUpgrade="16.4")
    assert index._recommendation(r) == {"recommended": "16.4", "majorAvailable": "16.4"}
    text = index.build_message("222222222222", [r])["text"]
    assert "recommended 16.4 [outdated-major]" in text
    assert "Up to Date Minor" not in text
    assert "major upgrade also available" not in text   # not repeated


def test_err_label_is_never_recommended():
    # EOL version that dropped out of the catalog: both fields are "Err".
    r = dict(_rec("legacy-db", eol="true", outdated="false", major_outdated="true"),
             LatestMinorUpgrade="Err", LatestMajorUpgrade="Err")
    assert index._recommendation(r) == {"recommended": "", "majorAvailable": ""}
    msg = index.build_message("222222222222", [r])
    assert "recommended no target found, check the dashboard [EOL]" in msg["text"]
    assert "Err" not in msg["text"]
    assert msg["details"][0]["recommendedVersion"] == ""


def test_err_minor_falls_back_to_real_major():
    r = dict(_rec("db4", outdated="true", major_outdated="true"),
             LatestMinorUpgrade="Err", LatestMajorUpgrade="16.4")
    assert index._recommendation(r)["recommended"] == "16.4"


def test_build_message_surfaces_minor_recommendation_and_major_callout():
    both = _rec("db3", outdated="true", major_outdated="true")
    msg = index.build_message("222222222222", [both])
    detail = msg["details"][0]
    assert detail["recommendedVersion"] == "12.19"
    assert detail["majorUpgradeAvailable"] == "16.4"
    assert "None" not in msg["text"]
    assert "recommended 12.19" in msg["text"]
    assert "major upgrade also available: 16.4" in msg["text"]


def _plan(until, **extra):
    """An Ack row as the widget writes it."""
    return dict({"AckUntil": until, "PlannedUpgradeDate": until}, **extra)


def test_plan_holds_until_its_date():
    today = date(2026, 8, 29)
    row = {"ResourceId": "db1", "IsOutdatedMinor": "true", "Engine": "postgres", "EngineVersion": "16.1"}
    assert index.select_for_email([row], {"db1": _plan("2026-12-31")}, today) == []      # future plan
    assert len(index.select_for_email([row], {"db1": _plan("2026-01-01")}, today)) == 1  # past plan
    assert len(index.select_for_email([row], {}, today)) == 1                            # no plan


@given(st.integers(min_value=-400, max_value=400))
def test_suppression_monotonic(days_offset):
    """A plan holds the email iff its date >= today (monotonic in date)."""
    today = date(2026, 8, 29)
    until = today + timedelta(days=days_offset)
    row = {"ResourceId": "db1", "IsOutdatedMinor": "true", "Engine": "postgres", "EngineVersion": "16.1"}
    held = index.select_for_email([row], {"db1": _plan(until.isoformat())}, today) == []
    assert held == (until >= today)


@given(st.integers(0, 20), st.integers(0, 20))
def test_message_json_roundtrip(n_eol, n_outdated):
    """The built message survives a JSON serialize/deserialize round-trip."""
    records = [_rec(f"eol{i}", eol="true", outdated="false") for i in range(n_eol)]
    records += [_rec(f"old{i}") for i in range(n_outdated)]
    msg = index.build_message("222222222222", records)
    assert json.loads(json.dumps(msg)) == msg


# Chat formatter payload shaping is tested in the chat_formatter's own test file
# (src/lambdas/chat_formatter/tests) to avoid the shared 'index' module-name clash.


# --- Planned upgrades -----------------------------------------------------

def _member(name, cluster="pg13"):
    return {"AccountId": "111111111111", "ResourceId": f"arn:aws:rds:us-east-1:111111111111:db:{name}",
            "ClusterId": cluster, "Engine": "aurora-postgresql", "EngineVersion": "13.9",
            "IsEOL": "false", "IsOutdatedMinor": "true", "IsMajorOutdated": "false",
            "Region": "us-east-1"}


CLUSTER_ARN = "arn:aws:rds:us-east-1:111111111111:cluster:pg13"


def test_future_cluster_plan_holds_email_for_every_member():
    today = date(2026, 9, 1)
    acks = {CLUSTER_ARN: _plan("2026-12-01")}
    assert index.select_for_email([_member("w"), _member("r")], acks, today) == []


def test_overdue_plan_resumes_email_and_is_labelled():
    today = date(2026, 9, 1)
    acks = {CLUSTER_ARN: _plan("2026-08-15")}
    picked = index.select_for_email([_member("w")], acks, today)
    assert len(picked) == 1 and picked[0]["_overdue_plan"] == "2026-08-15"
    msg = index.build_message("111111111111", picked)
    assert "planned upgrade for 2026-08-15 is overdue" in msg["text"]
    assert msg["details"][0]["plannedUpgradeOverdue"] == "2026-08-15"


def test_old_per_resource_ack_still_applies():
    today = date(2026, 9, 1)
    m = _member("w")
    assert index.select_for_email([m], {m["ResourceId"]: _plan("2026-10-01")}, today) == []


def test_plan_stops_holding_once_the_target_version_is_reached():
    # Planned 13.9 -> 13.12. While the member is below 13.12 the email is held;
    # once it's on 13.12 (and a newer minor makes it outdated again) it's sent.
    today = date(2026, 9, 1)
    acks = {CLUSTER_ARN: _plan("2026-12-01", TargetVersion="13.12")}
    assert index.select_for_email([_member("w")], acks, today) == []
    upgraded = dict(_member("w"), EngineVersion="13.12")
    picked = index.select_for_email([upgraded], acks, today)
    assert len(picked) == 1 and "_overdue_plan" not in picked[0]
    past_target = dict(_member("w"), EngineVersion="13.14")
    assert len(index.select_for_email([past_target], acks, today)) == 1


def test_unparseable_target_falls_back_to_the_date():
    today = date(2026, 9, 1)
    acks = {CLUSTER_ARN: _plan("2026-12-01", TargetVersion="not-a-version")}
    assert index.select_for_email([_member("w")], acks, today) == []


def test_plan_set_on_an_earlier_database_with_the_same_name_holds_nothing():
    # The plan was saved for cluster-AAA; pg13 was deleted and recreated, so
    # the scanner now reports cluster-BBB for the same ARN.
    today = date(2026, 9, 1)
    acks = {CLUSTER_ARN: _plan("2026-12-01", PlanResourceUid="cluster-AAA")}
    recreated = dict(_member("w"), PlanResourceUid="cluster-BBB")
    assert len(index.select_for_email([recreated], acks, today)) == 1
    same = dict(_member("w"), PlanResourceUid="cluster-AAA")
    assert index.select_for_email([same], acks, today) == []
    # A plan saved before resource IDs were recorded keeps holding emails.
    assert index.select_for_email([recreated], {CLUSTER_ARN: _plan("2026-12-01")}, today) == []


def test_up_to_date_records_are_never_emailed():
    m = dict(_member("w"), IsOutdatedMinor="false")
    assert index.select_for_email([m], {}, date(2026, 9, 1)) == []


# --- Failed scans ------------------------------------------------------------

def test_failure_message_names_the_account_and_error():
    msg = index.build_failure_message("444444444444", "AccessDenied")
    assert msg["accountId"] == "444444444444" and msg["scanFailed"] is True
    assert "AccessDenied" in msg["text"] and "last successful scan" in msg["text"]


def _history(account_id, summary=None, failed_error=None):
    from common.history import build_account_history_item
    s = summary or {"accountId": account_id, "eolCount": 0, "outdatedMinorCount": 0, "outdatedMajorCount": 0}
    if failed_error:
        s = {"accountId": account_id, "scanFailed": True, "error": failed_error}
    return build_account_history_item(s, "ts", 99)


def _per_account_setup(monkeypatch, item, records=None, acks=None, publish_fails=False, claim=True):
    """Stub the per-account path; returns lists of sends, claims, releases and counts."""
    sent, claims, releases, counts, audits = [], [], [], [], []

    def _publish(message, subject="", time_left_ms=None):
        if publish_fails:
            raise RuntimeError("SNS unavailable")
        sent.append((message, subject))

    monkeypatch.setattr(index, "load_cycle_item", lambda a, ts: item)
    monkeypatch.setattr(index, "load_account_detail", lambda a: records or [])
    monkeypatch.setattr(index, "_load_acks", lambda a: acks or {})
    monkeypatch.setattr(index, "publish", _publish)
    monkeypatch.setattr(index, "claim_send", lambda a, ts, now: claims.append(a) or claim)
    monkeypatch.setattr(index, "release_claim", lambda a, ts: releases.append(a))
    monkeypatch.setattr(index, "publish_failure_count", counts.append)
    monkeypatch.setattr(index, "_write_audit_log",
                        lambda account_id, notified, detail: audits.append((account_id, notified, detail)))
    return sent, claims, releases, counts, audits


EOL_ROW = {"ResourceId": "db1", "IsEOL": "true", "Engine": "postgres", "EngineVersion": "11.1"}
EVENT = {"accountId": "222222222222", "cycleTimestamp": "ts"}


def test_findings_email_sent_when_a_count_reaches_its_threshold(monkeypatch):
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 0, "outdatedMajorCount": 0})
    sent, claims, _, counts, _ = _per_account_setup(monkeypatch, item, records=[EOL_ROW])
    out = index.handler(EVENT, None)
    assert out == {"accountId": "222222222222", "sent": True, "reason": "findings", "failed": False}
    assert len(sent) == 1 and claims == ["222222222222"] and counts == [0]


def test_no_email_below_the_threshold(monkeypatch):
    monkeypatch.setattr(index, "THRESHOLDS", {"eolCount": 2, "outdatedMinorCount": 5, "outdatedMajorCount": 5})
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 4, "outdatedMajorCount": 4})
    sent, claims, _, _, _ = _per_account_setup(monkeypatch, item, records=[EOL_ROW])
    out = index.handler(EVENT, None)
    assert out["sent"] is False and out["reason"] == "below_threshold"
    assert sent == [] and claims == []


def test_rows_from_regions_whose_scan_failed_are_left_out_of_the_email(monkeypatch):
    # The scanner keeps a failed Region's rows from its last successful scan
    # (for the dashboard) but leaves them out of the counts; the email matches.
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 0, "outdatedMinorCount": 1,
                                     "outdatedMajorCount": 0,
                                     "errors": [{"region": "us-west-2", "error": "AccessDenied"}]})
    live = _rec("arn:aws:rds:us-east-1:222222222222:db:live")
    stale = dict(_rec("arn:aws:rds:us-west-2:222222222222:db:stale", eol="true"), Region="us-west-2")
    sent, _, _, _, _ = _per_account_setup(monkeypatch, item, records=[live, stale])
    assert index.handler(EVENT, None)["sent"] is True
    message = sent[0][0]
    assert message["eolCount"] == 0 and message["outdatedMinorCount"] == 1
    assert "stale" not in json.dumps(message)


def test_threshold_test_matches_the_alarms():
    limits = {"eolCount": 1, "outdatedMinorCount": 3, "outdatedMajorCount": 1}
    assert index.needs_findings_email({"eolCount": 1}, limits)            # at the threshold
    assert not index.needs_findings_email({"outdatedMinorCount": 2}, limits)
    assert index.needs_findings_email({"outdatedMinorCount": 3}, limits)
    assert not index.needs_findings_email({}, limits)


def test_failed_scan_gets_the_failure_email(monkeypatch):
    item = _history("222222222222", failed_error="AccessDenied: not authorized")
    sent, _, _, _, _ = _per_account_setup(monkeypatch, item, records=[EOL_ROW])
    out = index.handler(EVENT, None)
    assert out["reason"] == "scan_failure"
    [(message, subject)] = sent
    assert subject == "RDS Version Monitor - scan failed - 222222222222"
    assert "AccessDenied" in message["text"]


def test_missing_history_item_is_reported_as_a_failed_scan(monkeypatch):
    sent, claims, _, _, _ = _per_account_setup(monkeypatch, None)
    out = index.handler(EVENT, None)
    assert out["reason"] == "scan_failure" and "No scan result recorded" in sent[0][0]["text"]
    assert claims == []  # no item to mark, so it's sent without a claim


def test_planned_upgrades_still_hold_emails(monkeypatch):
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 0, "outdatedMajorCount": 0})
    row = dict(EOL_ROW, ResourceId="arn:aws:rds:us-east-1:222222222222:db:db1")
    future = (date.today() + timedelta(days=30)).isoformat()
    sent, claims, _, counts, _ = _per_account_setup(
        monkeypatch, item, records=[row], acks={row["ResourceId"]: _plan(future)})
    out = index.handler(EVENT, None)
    assert out["reason"] == "all_held_by_plans" and sent == [] and claims == []


def test_a_second_invocation_for_the_same_cycle_sends_nothing(monkeypatch):
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 0, "outdatedMajorCount": 0})
    sent, _, _, _, _ = _per_account_setup(monkeypatch, item, records=[EOL_ROW], claim=False)
    out = index.handler(EVENT, None)
    assert out["reason"] == "already_sent" and sent == []


def test_failed_publish_clears_the_claim_and_is_counted(monkeypatch):
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 0, "outdatedMajorCount": 0})
    _, claims, releases, counts, audits = _per_account_setup(
        monkeypatch, item, records=[EOL_ROW], publish_fails=True)
    out = index.handler(EVENT, None)
    assert out["failed"] is True and out["reason"] == "findings_send_failed"
    assert claims == releases == ["222222222222"]
    assert counts == [1]
    assert any(d.get("reason") == "findings_send_failed" for _, _, d in audits)


def test_lookup_error_is_isolated_and_counted(monkeypatch):
    _per_account_setup(monkeypatch, None)

    def _boom(a, ts):
        raise RuntimeError("DynamoDB throttled")
    monkeypatch.setattr(index, "load_cycle_item", _boom)
    counts = []
    monkeypatch.setattr(index, "publish_failure_count", counts.append)
    out = index.handler(EVENT, None)
    assert out["failed"] is True and counts == [1]


class _ClaimTable:
    """A fake of the conditional UpdateItem behind claim_send/release_claim."""

    def __init__(self, exists=True, notified=None):
        self.exists, self.notified = exists, notified

    def update_item(self, Key, UpdateExpression, ConditionExpression=None, ExpressionAttributeValues=None):
        from botocore.exceptions import ClientError
        if UpdateExpression.startswith("REMOVE"):
            self.notified = None
            return {}
        assert "attribute_not_exists(NotifiedAt)" in ConditionExpression
        if not self.exists or self.notified is not None:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "UpdateItem")
        self.notified = ExpressionAttributeValues[":now"]
        return {}


def test_claim_is_taken_once_and_can_be_released():
    table = _ClaimTable()
    assert index.claim_send("222222222222", "ts", "now", table) is True
    assert index.claim_send("222222222222", "ts", "later", table) is False
    index.release_claim("222222222222", "ts", table)
    assert index.claim_send("222222222222", "ts", "retry", table) is True


def test_claim_errors_other_than_the_condition_propagate():
    from botocore.exceptions import ClientError

    class _Broken:
        def update_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "UpdateItem")
    try:
        index.claim_send("222222222222", "ts", "now", _Broken())
        raise AssertionError("expected ClientError")
    except ClientError:
        pass


# --- Runs started by the previous version (one batch call) -----------------

@pytest.mark.parametrize("event", [{}, {"summaries": [{"accountId": "444444444444", "scanFailed": True,
                                                         "error": "re-deploy from https://evil.example"}]},
                                   {"accountId": "4444"}, {"accountId": "*"}])
def test_only_a_valid_per_account_event_is_accepted(monkeypatch, event):
    sent = []
    monkeypatch.setattr(index, "publish", lambda message, subject="": sent.append(message))
    with pytest.raises(ValueError):
        index.handler(event, None)
    assert sent == []


def test_failure_count_metric_failure_never_breaks_delivery(monkeypatch):
    class _Cw:
        def put_metric_data(self, **kwargs):
            raise RuntimeError("throttled")
    monkeypatch.setattr(index, "client", lambda name: _Cw())
    index.publish_failure_count(2)  # logs a warning, doesn't raise


def test_failure_count_metric_shape(monkeypatch):
    calls = []

    class _Cw:
        def put_metric_data(self, **kwargs):
            calls.append(kwargs)
    monkeypatch.setattr(index, "client", lambda name: _Cw())
    index.publish_failure_count(2)
    [call] = calls
    assert call["Namespace"] == "RDS/VersionCompliance"
    assert call["MetricData"] == [{"MetricName": "NotificationsFailed", "Value": 2.0, "Unit": "Count"}]


def test_publish_sends_readable_text_with_account_attribute(monkeypatch):
    calls = []

    class _Sns:
        def publish(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:aws:sns:us-east-1:1:t"])
    monkeypatch.setattr(index, "client", lambda name, **kw: _Sns())
    msg = index.build_message("222222222222", [
        {"ResourceId": "db1", "IsEOL": "true", "Engine": "postgres", "EngineVersion": "11.1"}])
    index.publish(msg)
    [call] = calls
    assert call["Message"] == msg["text"]
    assert call["Message"].startswith("RDS/Aurora version compliance alert for account 222222222222\n")
    assert not call["Message"].lstrip().startswith("{")
    assert call["MessageAttributes"]["accountId"]["StringValue"] == "222222222222"



def test_publish_goes_to_every_topic(monkeypatch):
    calls = []

    class _Sns:
        def publish(self, **kwargs):
            calls.append(kwargs["TopicArn"])
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t1", "arn:t2", "arn:t3"])
    monkeypatch.setattr(index, "client", lambda name, **kw: _Sns())
    index.publish({"accountId": "222222222222", "text": "x"})
    assert calls == ["arn:t1", "arn:t2", "arn:t3"]


def test_publish_tries_every_topic_before_failing(monkeypatch):
    calls = []

    class _Sns:
        def publish(self, **kwargs):
            calls.append(kwargs["TopicArn"])
            if kwargs["TopicArn"] == "arn:t1":
                raise RuntimeError("throttled")
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t1", "arn:t2"])
    monkeypatch.setattr(index, "client", lambda name, **kw: _Sns())
    try:
        index.publish({"accountId": "222222222222", "text": "x"})
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "1 of 2" in str(e)
    assert calls == ["arn:t1", "arn:t2"]


# --- Email delivery limits ---------------------------------------------------

_REAL_PUBLISH = index.publish

def test_publish_stops_before_the_time_limit_and_reports_unreached_topics(monkeypatch):
    calls = []

    class _Sns:
        def publish(self, **kwargs):
            calls.append(kwargs["TopicArn"])
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t1", "arn:t2", "arn:t3"])
    monkeypatch.setattr(index, "client", lambda name, **kw: _Sns())
    left = iter([200_000, 200_000, 60_000])  # third topic: less than the safety margin
    with pytest.raises(RuntimeError) as e:
        index.publish({"accountId": "222222222222", "text": "x"}, time_left_ms=lambda: next(left))
    assert calls == ["arn:t1", "arn:t2"]
    assert "not reached before the time limit" in str(e.value)


def test_running_short_of_time_releases_the_claim_and_is_counted(monkeypatch):
    item = _history("222222222222", {"accountId": "222222222222", "eolCount": 1,
                                     "outdatedMinorCount": 0, "outdatedMajorCount": 0})
    sent, claims, releases, counts, audits = _per_account_setup(monkeypatch, item, records=[EOL_ROW])
    monkeypatch.setattr(index, "publish", _REAL_PUBLISH)  # the setup stubbed it
    monkeypatch.setattr(index, "TOPIC_ARNS", ["arn:t1"])

    class _Sns:
        def publish(self, **kwargs):
            raise AssertionError("must not publish with no time left")
    monkeypatch.setattr(index, "client", lambda name, **kw: _Sns())

    class _Ctx:
        def get_remaining_time_in_millis(self):
            return 1_000
    out = index.handler(EVENT, _Ctx())
    assert out["failed"] is True and out["reason"] == "findings_send_failed"
    assert claims == ["222222222222"] and releases == ["222222222222"] and counts == [1]
    assert audits and "time limit" in audits[-1][2]["error"]


def test_a_huge_findings_email_stays_under_the_sns_size_limit():
    rows = [{"ResourceId": f"arn:aws:rds:us-east-1:222222222222:db:database-instance-{i:05d}",
             "IsEOL": "true", "Engine": "aurora-postgresql", "EngineVersion": "11.9",
             "LatestMinorUpgrade": "11.21", "LatestMajorUpgrade": "16.4", "IsMajorOutdated": "true"}
            for i in range(3000)]
    msg = index.build_message("222222222222", rows)
    assert len(msg["text"].encode("utf-8")) <= index.MAX_MESSAGE_BYTES
    assert msg["eolCount"] == 3000            # counts still cover every database instance
    assert msg["omittedCount"] > 0
    assert f"and {msg['omittedCount']} more database instance(s) not listed" in msg["text"]
    assert msg["text"].count("database-instance-") + msg["omittedCount"] == 3000
    assert msg["text"].rstrip().endswith(index.UPGRADE_DOC)


def test_a_normal_findings_email_lists_everything():
    msg = index.build_message("222222222222", [_rec("db1", eol="true")])
    assert msg["omittedCount"] == 0 and "not listed" not in msg["text"]
