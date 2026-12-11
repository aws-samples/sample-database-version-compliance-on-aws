"""
Date: August 29, 2026 (per-account notify: October 13, 2026)
Summary: Notification Handler Lambda. Called once per account, from that
    account's Distributed Map child, right after its scan. It reads the
    account's history item for the cycle: a failed scan gets the scan-failure
    email; otherwise, if any count reaches its threshold (the same test the
    per-account CloudWatch alarms apply), it loads the account's compliance
    rows, leaves out database instances held by a planned upgrade, and sends
    the findings email. Messages go to every alerts topic with an accountId message
    attribute, so filter policies route them to that account's owners only.
    Each email is sent at most once per account per cycle: a conditional write
    (NotifiedAt) on the history item makes retries and redrives safe.
Inputs: event { accountId, cycleTimestamp } + env vars (TOPIC_ARNS,
    COMPLIANCE_TABLE_NAME, ACK_TABLE_NAME, HISTORY_TABLE_NAME, THRESHOLD_*).
Outputs: { accountId, sent, reason, failed }.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set

from botocore.config import Config

from common.aws_helpers import client
from common.logging_config import get_logger
from common.plans import plan_key, plan_state
from common.history import history_key, summary_from_history_item
from common.scan_status import scan_error
from versionlib.upgrades import ERR, UP_TO_DATE_MINOR

ACCOUNT_ID_RE = re.compile(r"^\d{12}$")

# Every alerts topic (one per 180 owners), comma-separated. Each message goes
# to all of them; the accountId filters deliver it only to that account's owners.
TOPIC_ARNS = [a for a in os.environ.get("TOPIC_ARNS", "").split(",") if a]
COMPLIANCE_TABLE = os.environ.get("COMPLIANCE_TABLE_NAME", "")
ACK_TABLE = os.environ.get("ACK_TABLE_NAME", "")
# SNS rejects a message (body plus attributes) over the topic's maximum size,
# 256 KiB by default (Publish API reference). The email text is kept under
# this, so an account with very many findings still gets an email.
MAX_MESSAGE_BYTES = 250_000
# Publishing stops this long before the Lambda would time out, so the send
# is released, audited and counted instead of the function being killed
# mid-publish (which would leave the account's email unsent and uncounted).
PUBLISH_SAFETY_MS = 90_000
# SNS calls give up in bounded time (5 s to connect, 10 s to read, 4 attempts
# with adaptive backoff), so one slow publish can't overrun that margin.
SNS_CONFIG = Config(connect_timeout=5, read_timeout=10,
                    retries={"max_attempts": 4, "mode": "adaptive"})
HISTORY_TABLE = os.environ.get("HISTORY_TABLE_NAME", "")
# Same per-account thresholds as the CloudWatch alarms (cdk.json thresholds).
THRESHOLDS = {
    "eolCount": int(os.environ.get("THRESHOLD_EOL_COUNT", "1")),
    "outdatedMinorCount": int(os.environ.get("THRESHOLD_OUTDATED_MINOR_COUNT", "1")),
    "outdatedMajorCount": int(os.environ.get("THRESHOLD_OUTDATED_MAJOR_COUNT", "1")),
}
AUDIT_LOG_GROUP_NAME = os.environ.get("AUDIT_LOG_GROUP_NAME", "")
NAMESPACE = "RDS/VersionCompliance"
UPGRADE_DOC = "https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_UpgradeDBInstance.html"

log = get_logger("notification_handler")

# One log stream per cold start (Lambda instance), reused across invocations on
# that instance. CreateLogStream is idempotent-enough for our purposes: if the
# stream already exists (warm invocation) we swallow the "already exists" error
# rather than treating it as a failure.
_audit_stream_name: Optional[str] = None


def _query_account(table_name: str, account_id: str) -> List[Dict[str, Any]]:
    """All rows for one account in a table, following pagination (a single
       Query returns at most 1 MB)."""
    import boto3
    tbl = boto3.resource("dynamodb").Table(table_name)
    kwargs: Dict[str, Any] = {
        "KeyConditionExpression": "AccountId = :a",
        "ExpressionAttributeValues": {":a": account_id},
    }
    items: List[Dict[str, Any]] = []
    while True:
        resp = tbl.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _load_acks(account_id: str) -> Dict[str, Dict[str, Any]]:
    """Planned-upgrade (Ack) rows for an account: {ResourceId (plan key): row}."""
    if not ACK_TABLE:
        return {}
    return {str(i.get("ResourceId", "")): i for i in _query_account(ACK_TABLE, account_id)}


def plan_for(ack_index: Dict[str, Dict[str, Any]], record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Summary: The planned-upgrade row that applies to a record. A plan is keyed
        by the plan key (the cluster ARN for cluster members, so one plan
        covers the whole cluster); older acks keyed by the record's own
        ResourceId still apply.
    Args: ack_index ({ResourceId: Ack row}), record.
    Returns: the Ack row, or None.
    """
    return ack_index.get(plan_key(record)) or ack_index.get(str(record.get("ResourceId", "")))


def select_for_email(records: List[Dict[str, Any]], ack_index: Dict[str, Dict[str, Any]],
                     today: date) -> List[Dict[str, Any]]:
    """
    Summary: Choose which records go in an account's email. Includes every
        record that is EOL or outdated on minor or major (all three have
        alarms). A record whose plan is "planned" (common.plans.plan_state: the
        date is today or later, the database hasn't reached the plan's target
        version, and the plan was set on this database, not an earlier one with
        the same name) is held back. A record whose planned date has passed is
        included and marked with "_overdue_plan" so the email says the plan
        slipped. A plan that no longer applies holds nothing.
    Args: records, ack_index ({ResourceId: Ack row}), today.
    Returns: the records to include (copies where marked overdue).
    """
    out: List[Dict[str, Any]] = []
    for r in records:
        if not (r.get("IsEOL") == "true" or r.get("IsOutdatedMinor") == "true"
                or r.get("IsMajorOutdated") == "true"):
            continue
        plan = plan_for(ack_index, r)
        state = plan_state(r, plan, today)
        if state == "planned":
            continue
        if state == "overdue":
            r = dict(r, _overdue_plan=str(plan.get("PlannedUpgradeDate") or plan.get("AckUntil") or "")[:10])
        out.append(r)
    return out


def load_account_detail(account_id: str) -> List[Dict[str, Any]]:
    """Load compliance records for an account from DynamoDB."""
    if not COMPLIANCE_TABLE:
        return []
    return _query_account(COMPLIANCE_TABLE, account_id)


def failed_regions(summary: Dict[str, Any]) -> Set[str]:
    """
    Summary: The Regions whose scan failed this cycle. The scanner keeps those
        Regions' rows from their last successful scan for the dashboard, but
        leaves them out of the cycle's counts, so the email leaves them out too.
    Args: summary - the account's scan summary for the cycle.
    Returns: Region names.
    """
    return {str(e.get("region")) for e in (summary.get("errors") or [])
            if isinstance(e, dict) and e.get("region")}


# Status labels the scanner can store in LatestMinorUpgrade / LatestMajorUpgrade
# instead of a version (see versionlib.upgrades).
_TARGET_LABELS = {ERR, UP_TO_DATE_MINOR}

# Email text when neither field holds a version to recommend.
NO_TARGET_TEXT = "no target found, check the dashboard"


def _usable_target(value: Any) -> str:
    """A target field's value if it's a version, else "" (blank or a status label)."""
    text = str(value or "").strip()
    return "" if text in _TARGET_LABELS else text


def _recommendation(r: Dict[str, Any]) -> Dict[str, str]:
    """
    Summary: Determine the upgrade recommendation to surface in the
        notification, from the LatestMinorUpgrade / LatestMajorUpgrade fields
        the scanner writes.

        The PRIMARY recommendation is always the MINOR upgrade when one is
        available: minor upgrades stay within the same major and are the
        lowest-risk path (no breaking changes), so that is what an operator
        should apply first even if the database is also behind on major. The
        major upgrade, when available/needed, is surfaced as a separate
        "majorAvailable" callout so it is never hidden — it is a bigger,
        separately-planned change, not the immediate action.
    Args: r - a compliance record.
    Returns: {"recommended": <minor-preferred target or "">,
              "majorAvailable": <major target, or "" if none/not outdated>}.
    """
    # The target fields can also hold status labels ("Up to Date Minor" when
    # already on the newest minor; "Err" when no target could be worked out,
    # common for EOL versions that left the catalog). Those are fine as
    # dashboard status values but aren't versions to recommend, so treat them
    # as "no target" and fall back to the other field.
    minor_target = _usable_target(r.get("LatestMinorUpgrade"))
    major_target = _usable_target(r.get("LatestMajorUpgrade"))
    # Prefer the minor target as the primary, low-risk recommendation. Fall back
    # to the major target only if no minor target exists at all (e.g. already on
    # the newest minor of its major, or minor data unavailable).
    recommended = minor_target if (r.get("IsOutdatedMinor") == "true" and minor_target) else (
        minor_target or major_target
    )
    major_available = major_target if r.get("IsMajorOutdated") == "true" else ""
    return {"recommended": recommended, "majorAvailable": major_available}


def build_message(account_id: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Summary: Construct the notification payload for one account.
    Args: account_id, records (already suppression-filtered).
    Returns: a dict with human-readable + structured content.
    """
    eol = [r for r in records if r.get("IsEOL") == "true"]
    outdated = [r for r in records if r.get("IsOutdatedMinor") == "true"]
    major = [r for r in records if r.get("IsMajorOutdated") == "true"]
    lines = [
        # The adjacent strings below are joined on purpose into one line of text
        # (semgrep string-concat-in-list); they wrap a long line, not two items.
        f"RDS/Aurora version compliance alert for account {account_id}",
        f"EOL database instances: {len(eol)} | Outdated-minor database instances: "  # nosemgrep: string-concat-in-list
        f"{len(outdated)} | Outdated-major database instances: {len(major)}",
        "",
        "Database instances needing attention:",
    ]
    details = []
    # Bytes used so far by the email text: the header, plus room for the
    # "... more not listed" line and the guidance footer added below.
    used = sum(len(x.encode("utf-8")) + 1 for x in lines) + 600
    omitted = 0
    # Each database is listed once, under its most severe category
    # (EOL > outdated-minor > outdated-major). The counts above stay independent,
    # matching the CloudWatch metrics, so one database can count in several.
    for r in records:
        if r.get("IsEOL") == "true":
            category = "EOL"
        elif r.get("IsOutdatedMinor") == "true":
            category = "outdated-minor"
        elif r.get("IsMajorOutdated") == "true":
            category = "outdated-major"
        else:
            continue
        rec = _recommendation(r)
        recommended = rec["recommended"]
        major_available = rec["majorAvailable"]
        line = (
            f"  - {r.get('ResourceId')} ({r.get('Engine')} {r.get('EngineVersion')}) "
            f"-> recommended {recommended or NO_TARGET_TEXT} [{category}]"
        )
        # Skip the callout when the major target is already the recommendation
        # (no usable minor target), so it isn't repeated.
        if major_available and major_available != recommended:
            # Called out separately: a bigger, separately-planned change, not
            # the immediate low-risk action (which is the minor upgrade above).
            line += f" (major upgrade also available: {major_available})"
        if r.get("_overdue_plan"):
            line += f" (planned upgrade for {r['_overdue_plan']} is overdue)"
        size = len(line.encode("utf-8")) + 1
        if omitted or used + size > MAX_MESSAGE_BYTES:
            # Over SNS's message size limit the whole email would be rejected;
            # the rest are counted instead (the dashboard lists them all).
            omitted += 1
            continue
        used += size
        lines.append(line)
        details.append({
            "resourceId": r.get("ResourceId"),
            "engine": r.get("Engine"),
            "currentVersion": r.get("EngineVersion"),
            "recommendedVersion": recommended,
            "majorUpgradeAvailable": major_available,
            "isEOL": r.get("IsEOL") == "true",
            "region": r.get("Region"),
            "plannedUpgradeOverdue": r.get("_overdue_plan", ""),
        })
    if omitted:
        lines.append(f"  ... and {omitted} more database instance(s) not listed, to keep this "
                     "email within the SNS message size limit. The dashboard's detail table "
                     "lists them all.")
    lines += ["", f"Upgrade guidance: {UPGRADE_DOC}"]
    return {
        "accountId": account_id,
        "eolCount": len(eol),
        "outdatedMinorCount": len(outdated),
        "outdatedMajorCount": len(major),
        "omittedCount": omitted,
        "details": details,
        "text": "\n".join(lines),
    }


def build_failure_message(account_id: str, error: str) -> Dict[str, Any]:
    """
    Summary: The email for an account whose scan failed, so its owners know
        the dashboard and alarms are showing its last successful scan rather
        than current data.
    Args: account_id, error (short failure message).
    Returns: a dict with human-readable + structured content.
    """
    lines = [
        # The adjacent strings below are joined on purpose into one line of text
        # (semgrep string-concat-in-list); they wrap a long line, not two items.
        f"The RDS version monitor couldn't scan account {account_id} in the latest cycle.",
        f"Error: {error}",
        "",
        "Until a scan succeeds, the dashboard, alarms and detail table show this "  # nosemgrep: string-concat-in-list
        "account's last successful scan.",
        "",
        "Common causes:",
        "  - The read-only cross-account role isn't deployed in the account.",
        "  - The role's trust doesn't match the monitoring account's scanner role "  # nosemgrep: string-concat-in-list
        "(ScannerRoleName) or ExternalId.",
        "  - The role is missing the RDS Describe or ec2:DescribeRegions permissions.",
    ]
    return {"accountId": account_id, "scanFailed": True, "error": error,
            "text": "\n".join(lines)}


def publish(message: Dict[str, Any], subject: str = "",
            time_left_ms: Optional[Callable[[], int]] = None) -> None:
    """
    Summary: Publish to every alerts topic with an accountId attribute, so
        each topic's filter policies deliver it only to that account's owners.
        Publishing to all topics, rather than looking up which topic an owner
        is on, leaves nothing to keep in sync; the worst case during a partial
        deploy is a duplicate email, never a missed one. Stops before a topic
        when less than PUBLISH_SAFETY_MS of the Lambda's time is left, and
        reports the topics it didn't reach as failures.
    Args: message (with "text" and "accountId"), subject, time_left_ms (the
        Lambda context's get_remaining_time_in_millis; None for no budget).
    Returns: None.
    Exceptions: RuntimeError naming the topics that failed or weren't reached,
        after trying every topic the time allows.
    """
    if not TOPIC_ARNS:
        return
    sns = client("sns", config=SNS_CONFIG)
    failures = []
    for i, topic in enumerate(TOPIC_ARNS):
        if time_left_ms is not None and time_left_ms() < PUBLISH_SAFETY_MS:
            failures += [f"{t.rsplit(':', 1)[-1]}: not reached before the time limit"
                         for t in TOPIC_ARNS[i:]]
            break
        try:
            sns.publish(
                TopicArn=topic,
                Subject=subject or f"RDS Version Compliance Alert - {message['accountId']}",
                # Email subscribers get the Message string verbatim, so send the
                # readable text, not the JSON payload. Routing uses the accountId
                # message attribute below, not the body.
                Message=message["text"],
                MessageAttributes={
                    "accountId": {"DataType": "String", "StringValue": message["accountId"]},
                },
            )
        except Exception as e:  # try every topic before reporting
            failures.append(f"{topic.rsplit(':', 1)[-1]}: {e}")
    if failures:
        raise RuntimeError(f"publish failed for {len(failures)} of {len(TOPIC_ARNS)} topic(s): {failures[0]}")


def _ensure_audit_stream(logs_client) -> Optional[str]:
    """
    Summary: Ensure a log stream exists in the dedicated audit log group for
        this Lambda instance, creating it on first use. Reused for the lifetime
        of the execution environment (warm invocations write to the same stream).
    Args: logs_client - a boto3 'logs' client.
    Returns: the stream name, or None if AUDIT_LOG_GROUP_NAME is not configured.
    Exceptions: None (best-effort; failures are logged, never raised).
    """
    global _audit_stream_name
    if not AUDIT_LOG_GROUP_NAME:
        return None
    if _audit_stream_name is not None:
        return _audit_stream_name
    stream_name = f"{datetime.now(timezone.utc).strftime('%Y/%m/%d')}-{os.environ.get('AWS_LAMBDA_LOG_STREAM_NAME', 'stream')}"
    try:
        logs_client.create_log_stream(logGroupName=AUDIT_LOG_GROUP_NAME, logStreamName=stream_name)
    except logs_client.exceptions.ResourceAlreadyExistsException:
        pass
    except Exception as e:  # best-effort audit trail; never block notification delivery
        log.warning(f"could not create audit log stream: {e}")
        return None
    _audit_stream_name = stream_name
    return _audit_stream_name


def _write_audit_log(account_id: str, notified: bool, detail: Dict[str, Any]) -> None:
    """
    Summary: Write one durable audit entry (delivery outcome) to the dedicated
        90-day audit log group — separate from the function's
        own short-retention operational logs, since a Lambda can only stream
        stdout to a single bound log group. Best-effort: a failure here is logged
        via the normal logger but never blocks or fails notification delivery.
    Args: account_id, notified (whether a notification was actually published),
        detail (eolCount/outdatedMinorCount/etc, no secrets/PII beyond identifiers
        already present in the compliance data).
    Returns: None.
    Functions: _ensure_audit_stream.
    Exceptions: None (swallowed; audit-trail failures must not fail the cycle).
    """
    if not AUDIT_LOG_GROUP_NAME:
        return
    try:
        logs_client = client("logs")
        stream_name = _ensure_audit_stream(logs_client)
        if not stream_name:
            return
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "accountId": account_id,
            "notified": notified,
            **detail,
        }
        logs_client.put_log_events(
            logGroupName=AUDIT_LOG_GROUP_NAME,
            logStreamName=stream_name,
            logEvents=[{
                "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
                "message": json.dumps(entry),
            }],
        )
    except Exception as e:  # best-effort; never block/fail the notification cycle
        log.warning(f"audit log write failed for account {account_id}: {e}")


def publish_failure_count(count: int) -> None:
    """
    Summary: Publish NotificationsFailed for this run (0 when every send
        succeeded), which drives the NotificationsFailed alarm. Best-effort: a
        metric failure is logged and never stops delivery.
    Args: count - emails that couldn't be sent this run.
    Returns: None.
    """
    try:
        client("cloudwatch").put_metric_data(Namespace=NAMESPACE, MetricData=[{
            "MetricName": "NotificationsFailed", "Value": float(count), "Unit": "Count",
        }])
    except Exception as e:  # never fail the run over the metric itself
        log.warning(f"could not publish NotificationsFailed: {e}")


def _record_send_failure(account_id: str, reason: str, err: Exception) -> None:
    """Log and audit an email that couldn't be sent, so it isn't silently lost."""
    log.error(f"{reason} email for account {account_id} failed: {err}")
    _write_audit_log(account_id, notified=False,
                     detail={"reason": f"{reason}_send_failed", "error": str(err)[:500]})


# ---- Per-account notification (one call per account, from its Map child) ---

def load_cycle_item(account_id: str, cycle_ts: str) -> Optional[Dict[str, Any]]:
    """
    Summary: This account's history item for the cycle, written moments ago by
        its scanner or by the Step Functions catch. Strongly consistent read.
    Args: account_id, cycle_ts.
    Returns: the item, or None if none was written.
    """
    if not HISTORY_TABLE:
        return None
    import boto3
    resp = boto3.resource("dynamodb").Table(HISTORY_TABLE).get_item(
        Key=history_key(account_id, cycle_ts), ConsistentRead=True)
    return resp.get("Item")


def needs_findings_email(summary: Dict[str, Any], thresholds: Dict[str, int]) -> bool:
    """
    Summary: The same test the per-account CloudWatch alarms apply: an email
        is due when any count is at least its threshold. Comparing the
        scanner's counts directly (instead of reading alarm state, which only
        updates after metrics are published) lets each account be emailed
        right after its scan, and keeps emails and alarms in agreement.
    Args: summary (AccountSummary), thresholds ({eolCount, outdatedMinorCount,
        outdatedMajorCount}).
    Returns: bool.
    """
    return any(int(summary.get(key, 0) or 0) >= int(limit) for key, limit in thresholds.items())


def claim_send(account_id: str, cycle_ts: str, now_iso: str, table: Any = None) -> bool:
    """
    Summary: Mark this account's email for the cycle as sent, once. A
        conditional write on the history item makes sending idempotent: a
        retried task or a redriven run finds NotifiedAt already set and sends
        nothing.
    Args: account_id, cycle_ts, now_iso, table (a boto3 Table, for tests).
    Returns: True if this call claimed the send, False if it was already sent.
    Exceptions: Propagates DynamoDB errors other than the condition failing.
    """
    from botocore.exceptions import ClientError
    if table is None:
        import boto3
        table = boto3.resource("dynamodb").Table(HISTORY_TABLE)
    try:
        table.update_item(
            Key=history_key(account_id, cycle_ts),
            UpdateExpression="SET NotifiedAt = :now",
            ConditionExpression="attribute_exists(AccountId) AND attribute_not_exists(NotifiedAt)",
            ExpressionAttributeValues={":now": now_iso},
        )
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def release_claim(account_id: str, cycle_ts: str, table: Any = None) -> None:
    """Undo claim_send after a failed publish, so a retry can still send.
       Best-effort: a failure here is logged."""
    try:
        if table is None:
            import boto3
            table = boto3.resource("dynamodb").Table(HISTORY_TABLE)
        table.update_item(Key=history_key(account_id, cycle_ts), UpdateExpression="REMOVE NotifiedAt")
    except Exception as e:
        log.warning(f"could not clear NotifiedAt for {account_id}: {e}")


def notify_account(event: Dict[str, Any], today: Optional[date] = None,
                   time_left_ms: Optional[Callable[[], int]] = None) -> Dict[str, Any]:
    """
    Summary: Email one account's owners right after its scan, at most once
        per cycle.
        - Failed scan: the scan-failure email.
        - Otherwise, if any count reaches its threshold: the findings email,
          minus database instances held by a planned upgrade (nothing is sent
          if every finding is held).
        Never raises: a failure, including running short of time before every
        topic was reached, is logged, audited and counted (NotificationsFailed),
        and the send marker is cleared so a redriven run can send again. If
        the function is killed anyway, the state machine counts the failure
        (CountNotificationFailure).
    Args: event { accountId, cycleTimestamp }; today (for tests);
        time_left_ms (the Lambda context's get_remaining_time_in_millis).
    Returns: { accountId, sent, reason, failed }.
    """
    today = today or date.today()
    account_id = str(event["accountId"])
    cycle_ts = str(event.get("cycleTimestamp") or "")
    kind = "findings"
    claimed = False
    try:
        item = load_cycle_item(account_id, cycle_ts)
        summary = summary_from_history_item(item, account_id)
        err = scan_error(summary)
        if err is not None:
            kind = "scan_failure"
            message = build_failure_message(account_id, err)
            subject = f"RDS Version Monitor - scan failed - {account_id}"
        elif not needs_findings_email(summary, THRESHOLDS):
            publish_failure_count(0)
            return {"accountId": account_id, "sent": False, "reason": "below_threshold", "failed": False}
        else:
            skip = failed_regions(summary)
            records = [r for r in load_account_detail(account_id) if r.get("Region") not in skip]
            relevant = select_for_email(records, _load_acks(account_id), today)
            if not relevant:
                _write_audit_log(account_id, notified=False, detail={"reason": "no_unsuppressed_findings"})
                publish_failure_count(0)
                return {"accountId": account_id, "sent": False, "reason": "all_held_by_plans", "failed": False}
            message = build_message(account_id, relevant)
            subject = ""
        if item is not None:
            if not claim_send(account_id, cycle_ts, datetime.now(timezone.utc).isoformat()):
                log.info(f"email for {account_id} already sent this cycle; skipping")
                return {"accountId": account_id, "sent": False, "reason": "already_sent", "failed": False}
            claimed = True
        publish(message, subject=subject, time_left_ms=time_left_ms)
    except Exception as e:  # isolate this account
        if claimed:
            release_claim(account_id, cycle_ts)
        _record_send_failure(account_id, kind, e)
        publish_failure_count(1)
        return {"accountId": account_id, "sent": False, "reason": f"{kind}_send_failed", "failed": True}
    detail: Dict[str, Any] = {"reason": "scan_failed", "error": message.get("error")} if kind == "scan_failure" else {
        "eolCount": message["eolCount"],
        "outdatedMinorCount": message["outdatedMinorCount"],
        "outdatedMajorCount": message["outdatedMajorCount"],
        "omittedCount": message.get("omittedCount", 0),
    }
    _write_audit_log(account_id, notified=True, detail=detail)
    publish_failure_count(0)
    return {"accountId": account_id, "sent": True, "reason": kind, "failed": False}


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Lambda entry point, called per account ({accountId,
        cycleTimestamp}) from each Distributed Map child.
    Args: event, context.
    Returns: see notify_account.
    Exceptions: ValueError if accountId isn't a 12-digit account ID, so a
        malformed invocation sends nothing.
    """
    account_id = str((event or {}).get("accountId", ""))
    if not ACCOUNT_ID_RE.match(account_id):
        raise ValueError(f"invalid accountId {account_id[:20]!r}: must be 12 digits")
    return notify_account(event, time_left_ms=getattr(context, "get_remaining_time_in_millis", None))
