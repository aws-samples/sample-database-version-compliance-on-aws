"""
Date: October 13, 2026
Summary: Deploy-time subscription reconciler (a CloudFormation custom resource
    behind the CDK Provider framework). It makes the email subscriptions on the
    alerts topics match the owners in cdk.json (owners.json, built at synth),
    by comparing them with what's actually subscribed in SNS:
    - an email already subscribed (confirmed or pending) stays on the topic
      it's on, and a confirmed one's filter policy is updated in place when
      its accounts change (no re-confirmation);
    - an email not subscribed to any current topic (new, expired unconfirmed,
      or on a topic being retired) is subscribed to the current topic with the
      fewest subscriptions, which sends one confirmation email;
    - a confirmed email that's no longer listed is unsubscribed;
    - an email subscribed on more than one topic keeps only the first.
    A deploy that would unsubscribe more than 5 owners AND more than
    MAX_REMOVED_PERCENT of the confirmed subscriptions changes nothing and
    fails, so a bulk mistake in cdk.json can't unsubscribe everyone at once.
    A deploy that would delete an alerts topic (and with it its owners'
    subscriptions) also fails, unless MAX_REMOVED_PERCENT is 100.
    So any edit to cdk.json affects only the emails edited. Only email
    subscriptions are managed; other protocols on the topics are left alone.
    The work is idempotent and resumable: isComplete re-reads SNS and does
    whatever is still left, within a time budget per call, until nothing is.
Inputs: CloudFormation events with ResourceProperties { TopicArns, OwnersHash }
    + /opt/owners.json { owners: [{ email, accounts }] }.
Outputs: { PhysicalResourceId } / { IsComplete }.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

from common.aws_helpers import client
from common.logging_config import get_logger

log = get_logger("subscription_reconciler")

OWNERS_FILE = os.environ.get("OWNERS_FILE", "/opt/owners.json")
PHYSICAL_ID = "owner-email-subscriptions"
# SNS allows 200 subscription filter policies per topic by default.
MAX_PER_TOPIC = int(os.environ.get("MAX_SUBSCRIPTIONS_PER_TOPIC", "200"))
# SNS allows 5,000 pending (unconfirmed) subscriptions per account.
MAX_PENDING = int(os.environ.get("MAX_PENDING_SUBSCRIPTIONS", "5000"))
WORKERS = 8
# Stop starting new work this long before the Lambda would time out.
SAFETY_MS = 60_000
PENDING = "PendingConfirmation"
# Mass-unsubscribe guard (cdk.json subscriptionMaxRemovedPercent): a deploy
# that would remove more than this many owners AND more than this share of the
# confirmed subscriptions is refused. Removing this many or fewer is never
# blocked, so a small list can always change.
MAX_REMOVED_PERCENT = int(os.environ.get("SUBSCRIPTION_MAX_REMOVED_PERCENT", "20"))
MASS_REMOVAL_FLOOR = 5


class ReconcileError(Exception):
    """The desired subscriptions can't be applied; fails the deploy with the reason."""


def mask_email(email: str) -> str:
    """
    Summary: An owner address shortened for logs and error messages, so they
        don't hold owners' personal email addresses: the first character and
        the domain, e.g. "j***@example.com".
    Args: email.
    Returns: the masked address.
    """
    local, at, domain = str(email).partition("@")
    return f"{local[:1]}***{at}{domain}" if at else "***"


def load_owners(path: str = "") -> Dict[str, List[str]]:
    """
    Summary: The desired state: each owner email (lower-cased) and its
        sorted account IDs.
    Args: path (defaults to OWNERS_FILE).
    Returns: { email: [accountId, ...] }.
    Exceptions: ReconcileError if the file is missing or invalid.
    """
    try:
        with open(path or OWNERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ReconcileError(f"owners.json unreadable: {e}") from e
    owners: Dict[str, List[str]] = {}
    for o in data.get("owners", []) or []:
        email = str(o.get("email", "")).strip().lower()
        if email:
            owners[email] = sorted({str(a) for a in o.get("accounts", []) or []})
    return owners


def filter_policy(accounts: List[str]) -> Dict[str, List[str]]:
    """The subscription filter policy for an owner's accounts."""
    return {"accountId": sorted(accounts)}


def list_email_subscriptions(sns: Any, topic_arns: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    Summary: The actual state: every email subscription on each topic.
    Args: sns client, topic_arns.
    Returns: { topicArn: [{ email, arn, pending, filter? }] }, where filter is
        the parsed policy for confirmed subscriptions.
    """
    def one(topic: str) -> Tuple[str, List[Dict[str, Any]]]:
        subs: List[Dict[str, Any]] = []
        for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic):
            for s in page.get("Subscriptions", []):
                if s.get("Protocol") != "email":
                    continue
                arn = s.get("SubscriptionArn", "")
                pending = not arn.startswith("arn:")
                entry: Dict[str, Any] = {"email": str(s.get("Endpoint", "")).lower(), "arn": arn,
                                         "pending": pending}
                if not pending:
                    attrs = sns.get_subscription_attributes(SubscriptionArn=arn).get("Attributes", {})
                    try:
                        entry["filter"] = json.loads(attrs.get("FilterPolicy") or "null")
                    except ValueError:
                        entry["filter"] = None
                subs.append(entry)
        return topic, subs

    with ThreadPoolExecutor(max_workers=min(WORKERS, max(1, len(topic_arns)))) as pool:
        return dict(pool.map(one, topic_arns))


def plan(desired: Dict[str, List[str]], actual: Dict[str, List[Dict[str, Any]]],
         topic_arns: List[str], max_removed_percent: Optional[int] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Summary: The actions that make the actual subscriptions match the desired
        owners, keeping every existing owner where they are. Pure: no SNS calls.
    Args: desired { email: accounts }, actual (from list_email_subscriptions),
        topic_arns in order (the first topic is the original alerts topic).
    Returns: [(action, params)] with actions "subscribe", "set_filter",
        "unsubscribe".
    Exceptions: ReconcileError if a topic would exceed MAX_PER_TOPIC, new
        subscriptions would exceed MAX_PENDING, or too many owners would be
        unsubscribed at once (see check_mass_removal).
    """
    actions: List[Tuple[str, Dict[str, Any]]] = []
    counts = {t: len(actual.get(t, [])) for t in topic_arns}
    seen: Dict[str, Dict[str, Any]] = {}
    pending_total = 0
    # Confirmed subscriptions first, then pending, each in topic order, so a
    # confirmed subscription is always the one kept for an email.
    ordered = [(topic, sub) for topic in topic_arns for sub in actual.get(topic, [])]
    ordered.sort(key=lambda ts: (ts[1]["pending"], topic_arns.index(ts[0])))
    for topic, sub in ordered:
        email = sub["email"]
        if sub["pending"]:
            pending_total += 1
        if email in seen:
            # Already kept on another topic: one subscription per email. A
            # pending duplicate can't be unsubscribed; SNS expires it.
            if not sub["pending"]:
                actions.append(("unsubscribe", {"arn": sub["arn"], "email": email, "reason": "duplicate"}))
                counts[topic] -= 1
            continue
        if email not in desired:
            # Pending subscriptions can't be unsubscribed; SNS expires them.
            if not sub["pending"]:
                actions.append(("unsubscribe", {"arn": sub["arn"], "email": email, "reason": "removed"}))
                counts[topic] -= 1
            continue
        seen[email] = {"topic": topic, **sub}
        want = filter_policy(desired[email])
        if not sub["pending"] and sub.get("filter") != want:
            actions.append(("set_filter", {"arn": sub["arn"], "email": email, "policy": want}))
    confirmed = {sub["email"] for _, sub in ordered if not sub["pending"]}
    removed = sum(1 for action, p in actions if action == "unsubscribe" and p.get("reason") == "removed")
    check_mass_removal(removed, len(confirmed),
                       MAX_REMOVED_PERCENT if max_removed_percent is None else max_removed_percent)
    new = [e for e in sorted(desired) if e not in seen]
    if pending_total + len(new) > MAX_PENDING:
        raise ReconcileError(
            f"{len(new)} new subscriptions plus {pending_total} unconfirmed ones would exceed SNS's "
            f"{MAX_PENDING} pending subscriptions per account. Ask owners to confirm, or add owners in "
            "smaller batches.")
    for email in new:
        topic = min(topic_arns, key=lambda t: (counts[t], topic_arns.index(t)))
        if counts[topic] >= MAX_PER_TOPIC:
            raise ReconcileError(
                f"Every alerts topic already has {MAX_PER_TOPIC} subscriptions; can't add {mask_email(email)}. "
                "This shouldn't happen with the topic count computed from cdk.json; redeploy.")
        counts[topic] += 1
        actions.append(("subscribe", {"topic": topic, "email": email, "policy": filter_policy(desired[email])}))
    return actions


def check_mass_removal(removed: int, confirmed: int, max_percent: int) -> None:
    """
    Summary: Refuse a deploy that would unsubscribe a large share of owners at
        once. Blocked only when more than MASS_REMOVAL_FLOOR owners AND more
        than max_percent of the confirmed subscriptions would be removed.
    Args: removed - confirmed owners no longer in cdk.json; confirmed -
        distinct confirmed email subscriptions; max_percent.
    Returns: None.
    Exceptions: ReconcileError naming the counts and the setting to change.
    """
    if removed <= MASS_REMOVAL_FLOOR or confirmed == 0:
        return
    share = 100.0 * removed / confirmed
    if share > max_percent:
        raise ReconcileError(
            f"This deploy would unsubscribe {removed} of {confirmed} confirmed owners ({share:.0f}%), more than "
            f"subscriptionMaxRemovedPercent ({max_percent}%). Nothing was changed. If this is intended, raise "
            "subscriptionMaxRemovedPercent in cdk.json for one deploy; otherwise fix ownerEmails.")


def check_topic_retirement(old_topics: List[str], topics: List[str], owner_count: int,
                           max_percent: int) -> None:
    """
    Summary: Refuse a deploy that would delete an alerts topic, unless
        subscriptionMaxRemovedPercent is 100. A topic is deleted when the
        number of distinct owner emails drops below a multiple of 180 (one
        topic per 180). Deleting a topic deletes its subscriptions, so every
        owner on it has to confirm a new subscription email before getting
        alerts again. This check only compares the topic lists in the request:
        by the time it runs, this function's permissions no longer cover the
        topic being deleted, so it can't read who's subscribed there.
    Args: old_topics - TopicArns before this deploy; topics - after;
        owner_count - distinct owner emails after; max_percent.
    Returns: None.
    Exceptions: ReconcileError naming the topics and the setting to change.
    """
    dropped = [t for t in old_topics if t not in topics]
    if not dropped or max_percent >= 100:
        return
    names = ", ".join(t.rsplit(":", 1)[-1] for t in dropped)
    raise ReconcileError(
        f"This deploy would delete alerts topic(s) {names}. That happens when the number of distinct owner "
        f"emails drops below a multiple of 180 (there are now {owner_count}; each topic holds 180). Deleting "
        "a topic deletes its subscriptions, so its owners would get a new confirmation email and no alerts "
        "until they confirm it. Nothing was changed. If this is intended, set subscriptionMaxRemovedPercent "
        "to 100 in cdk.json for one deploy, then set it back.")


def owners_hash(path: str = "") -> str:
    """SHA-256 of the owners file as deployed (matches the OwnersHash property)."""
    with open(path or OWNERS_FILE, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def apply(sns: Any, actions: List[Tuple[str, Dict[str, Any]]], time_left_ms: Callable[[], int]) -> Tuple[int, List[str]]:
    """
    Summary: Apply actions in parallel until done or the time budget runs out.
        Each action is idempotent (subscribing an email that's already pending
        returns the same subscription), so a later call can redo whatever this
        one didn't finish.
    Args: sns client, actions, time_left_ms (remaining Lambda time).
    Returns: (number applied, error messages).
    """
    errors: List[str] = []

    def run(item: Tuple[str, Dict[str, Any]]) -> Optional[str]:
        if time_left_ms() < SAFETY_MS:
            return "skipped"
        action, p = item
        try:
            if action == "subscribe":
                sns.subscribe(TopicArn=p["topic"], Protocol="email", Endpoint=p["email"],
                              Attributes={"FilterPolicy": json.dumps(p["policy"])},
                              ReturnSubscriptionArn=True)
            elif action == "set_filter":
                sns.set_subscription_attributes(SubscriptionArn=p["arn"], AttributeName="FilterPolicy",
                                                AttributeValue=json.dumps(p["policy"]))
            elif action == "unsubscribe":
                sns.unsubscribe(SubscriptionArn=p["arn"])
            log.info(json.dumps({"event": action, "email": mask_email(p["email"]), "reason": p.get("reason", "")}))
            return None
        except Exception as e:
            return f"{action} {mask_email(p['email'])}: {e}"

    applied = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for result in pool.map(run, actions):
            if result is None:
                applied += 1
            elif result != "skipped":
                errors.append(result)
    return applied, errors


def reconcile(topic_arns: List[str], owners_path: str = "", sns: Any = None,
              time_left_ms: Callable[[], int] = lambda: 10 ** 9) -> bool:
    """
    Summary: One pass: read SNS, plan, apply.
    Args: topic_arns, owners_path, sns (client, for tests), time_left_ms.
    Returns: True when nothing is left to do.
    Exceptions: ReconcileError for a plan that can't be applied or any
        action that failed (the deploy fails, and CloudFormation rolls back).
    """
    if not topic_arns:
        raise ReconcileError("No alerts topics were passed to the reconciler.")
    sns = sns or client("sns")
    desired = load_owners(owners_path)
    actions = plan(desired, list_email_subscriptions(sns, topic_arns), topic_arns)
    if not actions:
        return True
    applied, errors = apply(sns, actions, time_left_ms)
    if errors:
        raise ReconcileError(f"{len(errors)} subscription change(s) failed; first: {errors[0]}")
    log.info(f"applied {applied} of {len(actions)} subscription change(s)")
    return False  # check again: confirm the state now matches


def on_event(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Provider onEvent. Returns a fixed physical ID, so an update never
        looks like a replacement (which would send a Delete for the old one).
        The work itself happens in is_complete.
    Args: event, context.
    Returns: { PhysicalResourceId }.
    """
    log.info(f"{event.get('RequestType')} subscription reconciler")
    return {"PhysicalResourceId": event.get("PhysicalResourceId") or PHYSICAL_ID}


def is_complete(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Summary: Provider isComplete, called until it returns IsComplete: true
        (up to the Provider's total timeout). Each call does as much of the
        remaining work as fits in its time budget. On Delete nothing is done:
        deleting the stack deletes the topics, which deletes their
        subscriptions. Nothing is done either when the request's OwnersHash
        doesn't match the deployed owners file. An update that would delete
        an alerts topic fails first (see check_topic_retirement).
    Args: event, context.
    Returns: { IsComplete }.
    Exceptions: ReconcileError, which fails the deploy with the reason.
    """
    if event.get("RequestType") == "Delete":
        return {"IsComplete": True}
    props = event.get("ResourceProperties") or {}
    expected = props.get("OwnersHash")
    try:
        actual = owners_hash()
    except OSError as e:
        raise ReconcileError(f"owners.json unreadable: {e}") from e
    if expected and expected != actual:
        # This request was made for a different owners list than the one this
        # function has (for example, a rollback that runs before the function's
        # owners layer is rolled back). Acting on it could undo the wrong
        # changes or hit the mass-removal guard again, so do nothing.
        log.warning("owners.json doesn't match this request's OwnersHash; leaving subscriptions unchanged")
        return {"IsComplete": True}
    topics = list(props.get("TopicArns") or [])
    if event.get("RequestType") == "Update":
        old_topics = list((event.get("OldResourceProperties") or {}).get("TopicArns") or [])
        check_topic_retirement(old_topics, topics, len(load_owners()), MAX_REMOVED_PERCENT)
    left = getattr(context, "get_remaining_time_in_millis", lambda: 10 ** 9)
    return {"IsComplete": reconcile(topics, time_left_ms=left)}
