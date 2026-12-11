"""
Date: August 29, 2026
Summary: Decides whether a version is behind the newest major track
    available for its engine (any number of major tracks behind counts).
Inputs: engine, current EngineVersion, available versions.
Outputs: True or False.
"""

from __future__ import annotations

from typing import List

from .models import EngineVersion


def is_major_outdated(engine: str, v: EngineVersion, available: List[EngineVersion]) -> bool:
    """
    Summary: True if the version is not on the latest available MAJOR TRACK for
        its engine (any number of major tracks behind counts — no
        threshold). The "major track" is (major, aurora_family), ordered
        lexicographically. For most engines aurora_family is None so this reduces
        to the community major. For Aurora MySQL the community major does NOT
        capture the real major progression — 8.0.mysql_aurora.3.x and
        8.4.mysql_aurora.8.4.x both parse to major=8, so a plain `major` compare
        would (wrongly) call 3.x "up to date" even though 8.4 is a newer major
        track. aurora_family (the aurora track major: 3 vs 8) distinguishes them.
    Args: engine, v, available (all available EngineVersions for the engine).
    Inputs: engine, v, available.
    Returns: True if a newer major track is available, else False.
    Functions: none.
    Exceptions: none.
    """
    def _track(ev: EngineVersion):
        # Order tracks by (community major, aurora track major). aurora_family is
        # None for non-Aurora-MySQL engines -> treated as 0 so ordering is total.
        return (ev.major, ev.aurora_family or 0)

    # Only versions of the same variant (e.g. Limitless) count: a database
    # can't move to a version of another variant.
    tracks = [_track(a) for a in available if a.engine == engine and a.variant == v.variant]
    if not tracks:
        return False
    return _track(v) < max(tracks)
