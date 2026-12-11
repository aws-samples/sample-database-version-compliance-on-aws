"""
Date: August 29, 2026
Summary: Shared AWS helpers: a boto3 client factory with adaptive retry/backoff
    and a helper to build STS-assumed-role sessions for cross-account
    access. Kept dependency-light for reuse across Lambdas.
Inputs: service names, region, role ARNs, optional ExternalId.
Outputs: boto3 clients / sessions.
"""

from __future__ import annotations

import os
from typing import Optional

import boto3
from botocore.config import Config

# Adaptive retries handle RDS Describe* throttling and transient errors.
_RETRY_CONFIG = Config(retries={"max_attempts": 8, "mode": "adaptive"})


def client(service: str, region: Optional[str] = None, session: Optional[boto3.Session] = None,
           config: Optional[Config] = None):
    """
    Summary: Create a boto3 client with adaptive retry configuration.
    Args: service, region, session, config (replaces the default retry
        configuration, e.g. to bound call time).
    Inputs: service, region, session, config.
    Returns: A boto3 client.
    Functions: None.
    Exceptions: None.
    """
    sess = session or boto3.Session()
    return sess.client(service, region_name=region, config=config or _RETRY_CONFIG)


def home_region() -> str:
    """
    Summary: The region this Lambda runs in (the monitoring region). Lambda
        sets AWS_REGION; AWS_DEFAULT_REGION is the fallback for local runs.
    Returns: a region name, or "" if neither is set.
    """
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""


# Lifetime of the cross-account session (STS minimum).
SESSION_SECONDS = 900


def partition_for_region(region: Optional[str] = None) -> str:
    """
    Summary: The ARN partition for a region ("aws", "aws-us-gov", "aws-cn"),
        so ARNs built here work outside the commercial partition. Uses the
        given region, else the Lambda's own region.
    Args: region - optional region name.
    Returns: the partition name; "aws" if the region is unknown or unset.
    """
    name = region or home_region()
    if not name:
        return "aws"
    try:
        return boto3.Session().get_partition_for_region(name) or "aws"
    except Exception:
        return "aws"


def assume_role_session(
    account_id: str,
    role_name: str,
    external_id: Optional[str] = None,
    region: Optional[str] = None,
) -> boto3.Session:
    """
    Summary: Assume the cross-account monitoring role and return a boto3 Session
        bound to the temporary credentials.
    Args: account_id, role_name, external_id, region.
    Inputs: account_id, role_name, external_id, region.
    Returns: A boto3.Session for the target account.
    Functions: client.
    Exceptions: botocore ClientError if AssumeRole fails (handled by caller).
    """
    sts = client("sts", region=region)
    role_arn = f"arn:{partition_for_region(region)}:iam::{account_id}:role/{role_name}"
    kwargs = {
        "RoleArn": role_arn,
        "RoleSessionName": "rds-version-monitor",
        # 15 minutes, the shortest STS allows and the scanner's timeout, so
        # the credentials don't outlive the scan.
        "DurationSeconds": SESSION_SECONDS,
    }
    if external_id:
        kwargs["ExternalId"] = external_id
    resp = sts.assume_role(**kwargs)
    creds = resp["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )
