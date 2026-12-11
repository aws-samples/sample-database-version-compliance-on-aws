"""
Date: August 29, 2026
Summary: Immutable domain models for versionlib. Defines the normalized
    EngineVersion structure, lifecycle status enum, per-version lifecycle
    entries, the LifecycleData mapping type, and the SupportWindow value object.
Inputs: None (type definitions).
Outputs: Dataclasses and an Enum used across the library.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Dict, Optional, Tuple


class LifecycleStatus(str, Enum):
    """Lifecycle status of an engine version as reported by RDS or overrides."""

    AVAILABLE = "available"
    DEPRECATED = "deprecated"
    EOL = "eol"


@dataclass(frozen=True, order=True)
class EngineVersion:
    """
    Summary: A normalized, comparable representation of an engine version.
        Ordering is by `sort_key`, a per-engine tuple of comparable segments
        produced by that engine's parser (see parsing.py). This lets each engine
        capture the segments that actually determine ordering (e.g. Aurora
        MySQL's aurora track, Db2's sb-build, Oracle's RU date), rather than a
        fixed major.minor.patch. `major`/`minor` remain for display and EOL
        lookups (keyed off the community/major base); `raw` preserves the
        original string for display and round-trip.
    Attributes:
        sort_key: Tuple of ints that drives both ordering and equality; the
            other fields don't take part in comparisons.
        engine: RDS engine identifier (e.g. 'postgres', 'aurora-mysql').
        major: Major version number (community/major base).
        minor: Minor version number (community/major base).
        patch: Optional patch/build number.
        aurora_family: The major-track discriminator: the aurora track major
            for Aurora MySQL (e.g. 3 or 8), the second component for MySQL and
            MariaDB (the 0 in 8.0), else None.
        variant: Any text after the version number that isn't an Extended
            Support release (for example "limitless" in Aurora PostgreSQL's
            "16.4-limitless"), lower-cased; "" for a standard version. A
            database can only move between versions of the same variant, so
            the outdated checks only compare versions with the same variant.
        raw: The original version string.
    """

    sort_key: Tuple[int, ...] = field(default=(), compare=True)
    engine: str = field(default="", compare=False)
    major: int = field(default=0, compare=False)
    minor: int = field(default=0, compare=False)
    patch: Optional[int] = field(default=None, compare=False)
    aurora_family: Optional[int] = field(default=None, compare=False)
    raw: str = field(default="", compare=False)
    variant: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        # If a parser did not supply an explicit sort_key, derive a sensible
        # default from major/minor/patch/aurora_family so ordering still works
        # for the simple engines and for direct construction in tests.
        if not self.sort_key:
            object.__setattr__(
                self,
                "sort_key",
                (self.major, self.minor, self.patch or 0, self.aurora_family or 0),
            )


@dataclass(frozen=True)
class SupportWindow:
    """
    Summary: Standard and extended support end dates for a version.
    Attributes:
        standard_support_end: Date standard support ends (or None if unknown).
        extended_support_end: Date extended support ends (or None if N/A).
    """

    standard_support_end: Optional[date] = None
    extended_support_end: Optional[date] = None


@dataclass(frozen=True)
class LifecycleEntry:
    """
    Summary: Lifecycle metadata for a specific engine major (and optional minor).
    Attributes:
        engine, major: Identify the engine/major this entry applies to.
        minor: Optional specific minor; None means it applies to the whole major.
        status: LifecycleStatus for the version.
        standard_support_end / extended_support_end: Support window dates.
    """

    engine: str
    major: int
    minor: Optional[int] = None
    status: LifecycleStatus = LifecycleStatus.AVAILABLE
    standard_support_end: Optional[date] = None
    extended_support_end: Optional[date] = None


# LifecycleData: keyed by (engine, major, minor), (engine, major, None) for a
# major-level entry, or (engine, major, ("track", n)) for a major track (see
# lifecycle.major_track_key) -> LifecycleEntry.
LifecycleData = Dict[Tuple[str, int, Optional[int]], LifecycleEntry]
