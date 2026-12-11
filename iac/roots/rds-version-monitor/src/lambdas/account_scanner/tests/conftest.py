"""
Date: August 29, 2026
Summary: Test path setup for the account_scanner Lambda: adds the lambda dir
    (for `index` and `common`) and the versionlib layer to sys.path.
Inputs: None.
Outputs: sys.path modifications.
"""

import os
import sys

_here = os.path.dirname(__file__)
_lambda_dir = os.path.join(_here, "..")
# versionlib layer python/ dir provides both `versionlib` and `common` packages.
_layer = os.path.join(_here, "..", "..", "..", "..", "layers", "versionlib", "python")

for p in (_lambda_dir, _layer):
    sys.path.insert(0, os.path.abspath(p))
