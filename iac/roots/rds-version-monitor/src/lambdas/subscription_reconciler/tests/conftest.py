"""
Date: October 13, 2026
Summary: Test path setup for the subscription reconciler Lambda.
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
