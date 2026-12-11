"""
Date: August 29, 2026
Summary: Works out which accounts have a confirmed email subscription on the
    alerts topic. Each owner's subscription carries an SNS filter policy that
    allowlists the account IDs it receives alerts for, so an account is
    "subscribed" when at least one CONFIRMED email subscription's filter policy
    includes it. Pending subscriptions (SubscriptionArn "PendingConfirmation")
    don't count. Run once per scan by the orchestrator; the result is passed to
    each account scanner and stored on that account's compliance rows.
Inputs: an SNS client and the alerts topic ARNs.
Outputs: the set of subscribed account IDs.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable, Optional, Set, Union

# Marks a confirmed subscription with no filter policy (it receives every
# account's alerts).
ALL_ACCOUNTS = "*"


def accounts_from_filter_policy(policy_json: Optional[str]) -> Set[str]:
    """
    Summary: The account IDs a subscription receives alerts for, from its SNS
        filter policy (an allowlist on the accountId message attribute).
    Args: policy_json - the FilterPolicy subscription attribute (or None).
    Returns: set of account IDs, or {ALL_ACCOUNTS} when there is no policy.
    """
    if not policy_json:
        return {ALL_ACCOUNTS}
    try:
        policy = json.loads(policy_json)
    except (TypeError, ValueError):
        return set()
    values = policy.get("accountId", []) if isinstance(policy, dict) else []
    return {v for v in values if isinstance(v, str)}


def _confirmed_email_arns(sns: Any, topic_arn: str) -> list:
    """The ARNs of a topic's confirmed email subscriptions."""
    arns = []
    for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic_arn):
        for sub in page.get("Subscriptions", []):
            arn = sub.get("SubscriptionArn", "")
            if sub.get("Protocol") == "email" and arn.startswith("arn:"):
                arns.append(arn)  # skips pending, deleted, and other protocols
    return arns


def subscribed_accounts(sns: Any, topic_arns: Union[str, Iterable[str]], workers: int = 8) -> Set[str]:
    """
    Summary: Accounts covered by at least one confirmed email subscription on
        any of the alerts topics. Topics are listed, and each subscription's
        filter policy read, in parallel, so a few thousand owners take seconds.
    Args: sns - a boto3 SNS client; topic_arns - one topic ARN or a list;
        workers - parallel calls.
    Returns: set of account IDs (may include ALL_ACCOUNTS).
    Exceptions: Propagates SNS errors to the caller.
    """
    topics = [topic_arns] if isinstance(topic_arns, str) else list(topic_arns)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        arns = [a for per_topic in pool.map(lambda t: _confirmed_email_arns(sns, t), topics) for a in per_topic]
        policies = pool.map(
            lambda a: sns.get_subscription_attributes(SubscriptionArn=a).get("Attributes", {}).get("FilterPolicy"),
            arns)
        accounts: Set[str] = set()
        for policy in policies:
            accounts |= accounts_from_filter_policy(policy)
    return accounts


def is_subscribed(account_id: str, accounts: Set[str]) -> bool:
    """True if the account is in the subscribed set (or a subscription covers all)."""
    return ALL_ACCOUNTS in accounts or account_id in accounts
