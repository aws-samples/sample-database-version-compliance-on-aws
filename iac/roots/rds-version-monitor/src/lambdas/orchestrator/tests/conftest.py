"""
Date: August 29, 2026
Summary: Test path setup for the orchestrator Lambda.
Inputs: None.
Outputs: sys.path modifications.
"""

import os
import sys

_here = os.path.dirname(__file__)
_lambda_dir = os.path.join(_here, "..")
_layer = os.path.join(_here, "..", "..", "..", "..", "layers", "versionlib", "python")
for p in (_lambda_dir, _layer):
    sys.path.insert(0, os.path.abspath(p))


import pytest


@pytest.fixture(autouse=True)
def _no_aws_setup_checks(monkeypatch):
    """Handler tests never call CloudWatch or CloudFormation for real."""
    import index
    monkeypatch.setattr(index, "STACK_PREFIX", "")
    monkeypatch.setattr(index, "publish_setup_checks", lambda leftover, failed: None, raising=False)
