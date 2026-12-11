"""
Date: August 29, 2026
Summary: pytest path setup so tests import the versionlib package from the
    layer's python/ directory without installation.
Inputs: None.
Outputs: sys.path modification.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
