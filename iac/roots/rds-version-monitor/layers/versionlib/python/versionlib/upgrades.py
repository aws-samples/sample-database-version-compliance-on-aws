"""
Date: August 29, 2026
Summary: Computes the latest allowed minor and major upgrade targets for a
    database version using RDS's authoritative ValidUpgradeTarget data (from
    describe-db-engine-versions), which encodes the real per-version, per-engine
    upgrade paths (including IsMajorVersionUpgrade). There is no guessing: when
    the running version has no entry in that data, the major target is "Err".
    The scanner reads the catalog with IncludeAll, so versions that are no
    longer available to create still have their entries.
Inputs: engine, current EngineVersion, an upgrade-target map, available versions.
Outputs: latest minor / latest major upgrade version strings (or "").
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .models import EngineVersion
from .parsing import parse_version, format_version, UnparseableVersionError

# UpgradeTargets maps (engine, raw_version_string) -> list of
# (target_version_string, is_major_upgrade). Keyed by the FULL version string
# because (engine, major, minor) is not unique per catalog entry (e.g. all
# aurora-mysql 8.0.mysql_aurora.3.xx.y share major=8/minor=0).
UpgradeTargets = Dict[Tuple[str, str], List[Tuple[str, bool]]]


def _parse_safe(engine: str, version: str) -> Optional[EngineVersion]:
    try:
        return parse_version(engine, version)
    except UnparseableVersionError:
        return None


def _newest(versions: List[EngineVersion]) -> Optional[EngineVersion]:
    return max(versions) if versions else None


ERR = "Err"
UP_TO_DATE_MINOR = "Up to Date Minor"


def _select_newest_target(engine: str, current: EngineVersion, targets: UpgradeTargets,
                          want_major: bool) -> str:
    """
    Summary: From RDS ValidUpgradeTarget for `current`, return the newest target
        of the requested kind (minor if want_major is False, major if True).
    Semantics:
        - current's version present in targets, and it has target(s) of this kind
          -> newest such target (ordered by the engine-aware sort_key).
        - present but no target of this kind -> "" (genuinely none offered).
        - current's version NOT present in the ValidUpgradeTarget map, or a
          parse/ordering failure occurs -> "Err" (we could not determine it).
    Args: engine, current, targets, want_major.
    Returns: version string, "" (none), or "Err".
    Functions: _parse_safe, _newest, format_version.
    Exceptions: None (failures are surfaced as "Err").
    """
    key = (engine, current.raw)
    if key not in targets:
        # No authoritative data for this exact version -> Err (no guessing).
        return ERR
    try:
        candidates = [
            ev for (v, is_major) in targets[key] if is_major == want_major
            for ev in [_parse_safe(engine, v)] if ev is not None
        ]
        # If there were raw targets of this kind but none could be parsed, that's
        # a parse failure -> Err; if there were simply none of this kind -> "".
        raw_of_kind = [v for (v, is_major) in targets[key] if is_major == want_major]
        if raw_of_kind and not candidates:
            return ERR
        best = _newest(candidates)
        return (best.raw or format_version(best)) if best else ""
    except Exception:
        return ERR


def latest_minor_upgrade(engine: str, current: EngineVersion, targets: UpgradeTargets,
                         available: List[EngineVersion]) -> str:
    """
    Summary: The newest available MINOR build within `current`'s major track,
        from the engine-version catalog (`available`). This is catalog-based
        rather than ValidUpgradeTarget-based, because some engines (e.g. SQL
        Server) expose no minor entries in ValidUpgradeTarget even when the DB is
        fully current within its major. Semantics:
          - a newer same-major-track build exists -> that version (the target).
          - already on the newest build in its major track -> "Up to Date Minor".
          - no catalog versions for this engine/major track -> "Err".
        The "same major track" discriminator is (major, aurora_family): for most
        engines aurora_family is None so this is just `major`, but for Aurora
        MySQL the community base (major=8) is shared across genuinely different
        major tracks (e.g. 8.0.mysql_aurora.3.x vs 8.4.mysql_aurora.8.4.x), which
        are distinguished by aurora_family (the aurora track major). Without this
        the 8.4.x track would be mistaken for a minor of the 8.0.x/3.x track.
    Args: engine, current, targets (unused for minor), available.
    Returns: version string, "Up to Date Minor", or "Err".
    Functions: _newest, format_version.
    Exceptions: None (failures surface as "Err").
    """
    try:
        same_major = [
            a for a in available
            if a.engine == engine
            and a.major == current.major
            and a.aurora_family == current.aurora_family
            and a.variant == current.variant
        ]
        if not same_major:
            return ERR
        newest = _newest(same_major)
        if newest is None:
            return ERR
        # Already on (or ahead of) the newest known build in this major.
        if newest <= current:
            return UP_TO_DATE_MINOR
        return newest.raw or format_version(newest)
    except Exception:
        return ERR


def latest_major_upgrade(engine: str, current: EngineVersion, targets: UpgradeTargets,
                         available: List[EngineVersion]) -> str:
    """
    Summary: Newest allowed MAJOR upgrade (IsMajorVersionUpgrade == true) for
        `current`, from RDS ValidUpgradeTarget. "" if none offered, "Err" if the
        version is not in the authoritative data or a failure occurs.
    Args: engine, current, targets, available (unused; kept for signature parity).
    Returns: version string, "" or "Err".
    Functions: _select_newest_target.
    """
    return _select_newest_target(engine, current, targets, want_major=True)
