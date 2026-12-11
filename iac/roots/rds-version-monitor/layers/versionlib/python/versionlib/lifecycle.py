"""
Date: August 29, 2026
Summary: EOL and support-window determination plus outdated-minor detection for
    a parsed EngineVersion, using LifecycleData built from
    DescribeDBEngineVersions (versions) and DescribeDBMajorEngineVersions
    (support dates). Determines EOL, outdated minor, and standard vs
    extended support.
Inputs: engine, EngineVersion, LifecycleData, available versions, thresholds.
Outputs: booleans and SupportWindow.
"""

from __future__ import annotations

from datetime import date
from typing import List, Optional

from .models import EngineVersion, LifecycleData, LifecycleStatus, SupportWindow


def major_track_key(engine: str, v: EngineVersion):
    """
    Summary: The lifecycle key identifying a version's MAJOR TRACK. Support-window
        / EOL data is recorded at the major level, but "major" is engine-specific:
        for postgres/aurora-postgresql it is the integer `major` (aurora_family is
        None); for MySQL/MariaDB the community `major` is shared across genuinely
        different major tracks (8.0 vs 8.4), distinguished by `aurora_family`.
        Aurora MySQL is keyed by its MySQL version (5.7, 8.0, 8.4). Both the
        support-dates API ("8.4") and running versions ("8.4.mysql_aurora.8.4.10")
        start with it, so the two always produce the same key with no mapping
        between MySQL versions and Aurora major versions.
    Args: engine, v.
    Returns: (engine, major, ("mysql", minor)) for Aurora MySQL; (engine, major,
        None) when there is no track discriminator; else
        (engine, major, ("track", aurora_family)).
    """
    if engine == "aurora-mysql":
        return (engine, v.major, ("mysql", v.minor))
    if v.aurora_family is None:
        return (engine, v.major, None)
    return (engine, v.major, ("track", v.aurora_family))


def _lookup(engine: str, v: EngineVersion, lifecycle: LifecycleData):
    """Return the most specific lifecycle entry: exact (engine,major,minor), then
       the major-track entry (track-aware so MySQL 8.0 and 8.4 don't collide)."""
    return (
        lifecycle.get((engine, v.major, v.minor))
        or lifecycle.get(major_track_key(engine, v))
        # Backwards-compatible fallback for entries keyed the old plain way.
        or lifecycle.get((engine, v.major, None))
    )


def _resolve_support_window(engine: str, v: EngineVersion, lifecycle: LifecycleData) -> SupportWindow:
    """
    Summary: Resolve the support window for a version by COALESCING the
        minor-specific entry and the major-level entry. This matters because RDS
        support dates are a MAJOR-version concept: the scanner records them on the
        major-level entry (engine, major, None), while the per-version catalog
        loop also creates minor-specific entries (engine, major, minor) that carry
        NO dates. A naive "minor entry OR major entry" lookup returns the
        dateless minor entry first and never sees the major-level dates. So here
        we take each date from the minor entry if present, else fall back to the
        major-level entry. This is order-independent and works whether or not a
        minor-specific entry exists.
    Args: engine, v, lifecycle.
    Returns: SupportWindow (dates may be None if neither entry supplies them).
    Functions: none.
    Exceptions: None.
    """
    minor_entry = lifecycle.get((engine, v.major, v.minor))
    major_entry = (
        lifecycle.get(major_track_key(engine, v))
        or lifecycle.get((engine, v.major, None))
    )
    std = None
    ext = None
    if minor_entry is not None:
        std = minor_entry.standard_support_end
        ext = minor_entry.extended_support_end
    if std is None and major_entry is not None:
        std = major_entry.standard_support_end
    if ext is None and major_entry is not None:
        ext = major_entry.extended_support_end
    return SupportWindow(standard_support_end=std, extended_support_end=ext)


def support_dates(engine: str, v: EngineVersion, lifecycle: LifecycleData) -> SupportWindow:
    """
    Summary: Resolve the standard/extended support window for a version. Dates are
        coalesced from the minor-specific and major-level lifecycle entries (see
        _resolve_support_window) because RDS support windows are recorded at the
        major level while the catalog also creates dateless minor entries.
    Args: engine, v, lifecycle.
    Inputs: engine, v, lifecycle.
    Returns: SupportWindow (both dates may be None if unknown).
    Functions: _resolve_support_window.
    Exceptions: None.
    """
    return _resolve_support_window(engine, v, lifecycle)


def on_extended_support(
    engine: str,
    v: EngineVersion,
    lifecycle: LifecycleData,
    today: Optional[date] = None,
) -> bool:
    """
    Summary: Determine whether a version is currently in the RDS Extended Support
        window. AWS auto-enrolls a major version in Extended Support
        once RDS standard support ends and keeps it there until Extended Support
        itself ends (after which RDS force-upgrades). So a version is "on extended
        support" when standard support has ended but extended support has not:
            standard_support_end < today <= extended_support_end
        Only open-source engines (MySQL, PostgreSQL and their Aurora variants)
        have an extended-support window; commercial engines (SQL Server, Oracle,
        Db2) never populate extended_support_end, so this always returns False for
        them — which is correct, they are not eligible for RDS Extended Support.
    Args:
        engine, v, lifecycle.
        today: Reference date (defaults to date.today()); injectable for tests.
    Inputs: engine, v, lifecycle, today.
    Returns: True if currently within the extended-support window, else False.
    Functions: _resolve_support_window.
    Exceptions: None.
    """
    window = _resolve_support_window(engine, v, lifecycle)
    if window.standard_support_end is None or window.extended_support_end is None:
        return False
    ref = today or date.today()
    return window.standard_support_end < ref <= window.extended_support_end


def is_eol(
    engine: str,
    v: EngineVersion,
    lifecycle: LifecycleData,
    treat_standard_support_end_as_eol: bool = True,
    today: Optional[date] = None,
) -> bool:
    """
    Summary: Determine whether a version is end-of-life. A version is EOL
        when its lifecycle status is EOL, or when it has run out of ALL support as
        of `today`. "Out of all support" is deliberately distinct from being on
        RDS Extended Support:
          - Open-source engines eligible for RDS Extended Support (MySQL,
            PostgreSQL and their Aurora variants) are NOT EOL merely because
            standard support ended — while within the extended-support window
            they are still supported (and reported separately via
            on_extended_support). They become EOL only once EXTENDED support ends.
          - An engine with a standard-support date but no extended-support
            window (MariaDB) is EOL once standard support ends.
          - With no support dates at all, a version is EOL only if its status
            is EOL. RDS publishes no dates for SQL Server, Oracle or Db2
            (DescribeDBMajorEngineVersions returns them only for the open-source
            engines), so those engines are never EOL here.
        This keeps EOL and "on extended support" as separate, non-overlapping
        states: a database on extended support is a warning (still supported),
        not end-of-life.
    Args:
        engine, v, lifecycle.
        treat_standard_support_end_as_eol: When True (default), a version whose
            support has fully ended counts as EOL — extended-support end for
            eligible engines, standard-support end for engines with no extended
            window. When False, only an explicit EOL lifecycle status counts.
        today: Reference date (defaults to date.today()); injectable for tests.
    Inputs: engine, v, lifecycle, flags.
    Returns: True if EOL, else False.
    Functions: _resolve_support_window.
    Exceptions: None.
    """
    entry = _lookup(engine, v, lifecycle)
    if entry is None:
        return False
    if entry.status == LifecycleStatus.EOL:
        return True
    if treat_standard_support_end_as_eol:
        # Dates are major-level; coalesce so a dateless minor entry can't mask them.
        window = _resolve_support_window(engine, v, lifecycle)
        ref = today or date.today()
        # An end date is the last day of support: RDS returns it as the end of
        # that day (23:59:59.999 UTC), so EOL starts the day after.
        if window.extended_support_end is not None:
            # Eligible for extended support: EOL only once EXTENDED support ends.
            # (While past standard-end but within extended-end the DB is "on
            # extended support", not EOL.)
            if window.extended_support_end < ref:
                return True
        elif window.standard_support_end is not None:
            # No extended-support window (MariaDB): standard-support end is
            # the end of all support, hence EOL.
            if window.standard_support_end < ref:
                return True
    return False


def is_outdated_minor(
    engine: str,
    v: EngineVersion,
    available: List[EngineVersion],
    threshold: int = 0,
) -> bool:
    """
    Summary: Determine whether a version is an outdated minor: more than
        `threshold` newer builds are available within the same major track. This
        counts NEWER builds by the engine-aware `sort_key` ordering rather than
        subtracting the community `minor` integer — because for some engines the
        community minor does not capture the real progression. Notably Aurora
        MySQL versions like 8.0.mysql_aurora.3.04.0 and ...3.13.0 all parse to
        minor=0 (the community base 8.0), so a minor-integer subtraction would
        (wrongly) say they are equal; the aurora track (3.04 -> 3.13) is what
        actually advances and is encoded in sort_key. "Same major track" is
        (major, aurora_family): for most engines aurora_family is None so it is
        just the major; for Aurora MySQL it keeps the 8.0.x/3.x track separate
        from the 8.4.x track. At threshold 0, ANY newer build in the track makes
        the version outdated.
    Args:
        engine, v: the engine and version under test.
        available: all available EngineVersions for the engine.
        threshold: allowed number of newer builds before "outdated" (default 0 =
            any newer build in the track makes the version outdated).
    Inputs: engine, v, available, threshold.
    Returns: True if more than `threshold` newer builds exist, else False.
    Functions: None.
    Exceptions: None.
    """
    same_track = [
        a for a in available
        if a.engine == engine
        and a.major == v.major
        and a.aurora_family == v.aurora_family
        and a.variant == v.variant
    ]
    if not same_track:
        return False
    # Count distinct builds strictly newer than v (by the engine-aware sort_key).
    newer = {a.sort_key for a in same_track if a.sort_key > v.sort_key}
    return len(newer) > threshold
