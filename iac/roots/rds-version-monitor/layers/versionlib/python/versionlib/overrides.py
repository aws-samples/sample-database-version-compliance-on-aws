"""
Date: August 29, 2026
Summary: Merges dynamically-discovered lifecycle data (from
    DescribeDBEngineVersions) with a static override map. Overrides
    take precedence per key. The merge is pure and idempotent: merging the same
    overrides again yields an equal result.
Inputs: two LifecycleData maps (dynamic base, overrides).
Outputs: a new merged LifecycleData map.
"""

from __future__ import annotations

from .models import LifecycleData


def merge_lifecycle(dynamic: LifecycleData, overrides: LifecycleData) -> LifecycleData:
    """
    Summary: Produce a new LifecycleData where entries from `overrides` replace
        matching keys in `dynamic`. Inputs are not mutated.
    Args:
        dynamic: lifecycle data discovered at runtime.
        overrides: curated static entries that win on conflict.
    Inputs: dynamic, overrides.
    Returns: a new merged LifecycleData dict.
    Functions: None.
    Exceptions: None.
    """
    merged: LifecycleData = dict(dynamic)
    merged.update(overrides)
    return merged
