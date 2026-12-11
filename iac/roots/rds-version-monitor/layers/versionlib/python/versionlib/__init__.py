"""
Date: August 29, 2026
Summary: versionlib is a pure, AWS-independent library for engine-agnostic RDS
    and Aurora database version analysis. It parses engine version strings,
    determines end-of-life (EOL) and support-window status, detects outdated
    minor versions, and finds the newest available upgrade targets. It has no boto3
    or I/O dependencies so it can be unit- and property-tested in isolation and
    reused across Lambdas (scanner, notification handler, dashboard widget).
Inputs: engine name strings, engine version strings, and lifecycle data maps.
Outputs: EngineVersion, SupportWindow, and boolean/version analysis results.
"""

from .models import EngineVersion, LifecycleEntry, LifecycleData, SupportWindow, LifecycleStatus
from .parsing import parse_version, format_version, UnparseableVersionError
from .lifecycle import is_eol, support_dates, is_outdated_minor, on_extended_support, major_track_key
from .recommend import is_major_outdated
from .upgrades import latest_minor_upgrade, latest_major_upgrade, UpgradeTargets
from .overrides import merge_lifecycle

__all__ = [
    "EngineVersion",
    "LifecycleEntry",
    "LifecycleData",
    "SupportWindow",
    "LifecycleStatus",
    "parse_version",
    "format_version",
    "UnparseableVersionError",
    "is_eol",
    "support_dates",
    "is_outdated_minor",
    "on_extended_support",
    "major_track_key",
    "is_major_outdated",
    "latest_minor_upgrade",
    "latest_major_upgrade",
    "UpgradeTargets",
    "merge_lifecycle",
]
