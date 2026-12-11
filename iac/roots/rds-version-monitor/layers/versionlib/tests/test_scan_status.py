"""
Date: August 29, 2026
Summary: Tests for common.scan_status: failed scans are recognized from both
    the Step Functions catch output and the scanner's all-regions-failed mark,
    successful scans aren't, and error text is short.
Inputs: None.
Outputs: pytest test results.
"""

import json

from common.scan_status import MAX_ERROR_LEN, failed_accounts, partial_accounts, scan_error


def test_catch_output_uses_lambda_error_message():
    summary = {"accountId": "222222222222", "scanFailed": True, "error": {
        "Error": "ClientError",
        "Cause": json.dumps({"errorMessage": "AccessDenied when calling AssumeRole"}),
    }}
    assert scan_error(summary) == "AccessDenied when calling AssumeRole"


def test_catch_output_falls_back_to_error_name():
    assert scan_error({"scanFailed": True, "error": {"Error": "States.Timeout"}}) == "States.Timeout"


def test_scanner_string_error():
    assert scan_error({"scanFailed": True, "error": "All 2 region(s) failed."}) == \
        "All 2 region(s) failed."


def test_successful_scan_is_not_failed():
    # Some regions failing doesn't make the whole scan a failure.
    assert scan_error({"accountId": "1", "total": 3, "errors": [{"region": "x"}]}) is None


def test_error_text_is_truncated():
    assert len(scan_error({"scanFailed": True, "error": "x" * 1000})) == MAX_ERROR_LEN


def test_failed_accounts_lists_only_failures_in_order():
    summaries = [
        {"accountId": "333333333333", "scanFailed": True, "error": "boom"},
        {"accountId": "222222222222", "total": 1},
        {"accountId": "444444444444", "scanFailed": True, "error": {"Error": "E"}},
    ]
    assert failed_accounts(summaries) == [
        {"accountId": "333333333333", "error": "boom"},
        {"accountId": "444444444444", "error": "E"},
    ]


def test_partial_accounts_lists_region_failures_but_not_failed_scans():
    summaries = [
        {"accountId": "111111111111", "errors": []},
        {"accountId": "222222222222", "errors": [
            {"region": "eu-west-1", "error": "AccessDenied " + "x" * 400},
            {"region": "ap-south-1", "error": "AccessDenied"}]},
        {"accountId": "333333333333", "scanFailed": True, "error": "All 2 region(s) failed",
         "errors": [{"region": "us-east-1", "error": "x"}]},
    ]
    assert partial_accounts(summaries) == [{
        "accountId": "222222222222", "regions": ["ap-south-1", "eu-west-1"],
        "error": ("AccessDenied " + "x" * 400)[:MAX_ERROR_LEN]}]

