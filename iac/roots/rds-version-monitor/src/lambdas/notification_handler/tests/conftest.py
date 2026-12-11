"""
Date: August 29, 2026
Summary: Test path setup for the notification_handler Lambda (also imports the
    chat_formatter for its formatting tests).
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
