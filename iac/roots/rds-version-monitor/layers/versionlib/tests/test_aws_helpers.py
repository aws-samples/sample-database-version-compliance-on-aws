"""
Date: August 29, 2026
Summary: Tests for common.aws_helpers: the cross-account role ARN uses the
    partition of the region the Lambda runs in (aws, aws-us-gov, aws-cn)
    instead of a hard-coded "aws".
Inputs: None.
Outputs: pytest test results.
"""

import pytest

from common import aws_helpers


@pytest.mark.parametrize("region,partition", [
    ("us-east-1", "aws"),
    ("eu-west-1", "aws"),
    ("us-gov-west-1", "aws-us-gov"),
    ("cn-north-1", "aws-cn"),
])
def test_partition_for_region(region, partition):
    assert aws_helpers.partition_for_region(region) == partition


def test_partition_defaults_to_lambda_region(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-gov-east-1")
    assert aws_helpers.partition_for_region() == "aws-us-gov"


def test_partition_falls_back_to_aws_when_unset(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert aws_helpers.partition_for_region() == "aws"


def test_assume_role_arn_uses_the_lambda_partition(monkeypatch):
    calls = []

    class _Sts:
        def assume_role(self, **kwargs):
            calls.append(kwargs)
            return {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s",
                                    "SessionToken": "t"}}

    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    monkeypatch.setattr(aws_helpers, "client", lambda *a, **k: _Sts())
    aws_helpers.assume_role_session("222222222222", "RDSVersionMonitoringRole", "x")
    assert calls[0]["RoleArn"] == "arn:aws-cn:iam::222222222222:role/RDSVersionMonitoringRole"
    assert calls[0]["ExternalId"] == "x"
    # The session lasts 15 minutes, no longer than one scan.
    assert calls[0]["DurationSeconds"] == 900
