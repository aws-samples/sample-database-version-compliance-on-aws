"""
Date: August 29, 2026
Summary: Tests for merge_lifecycle. Covers idempotence and non-mutation of
    inputs, plus override-precedence example.
Inputs: None.
Outputs: pytest test results.
"""

from hypothesis import given
from hypothesis import strategies as st

from versionlib.models import LifecycleEntry, LifecycleStatus
from versionlib.overrides import merge_lifecycle


def _entry(engine, major, status):
    return LifecycleEntry(engine, major, status=status)


def test_override_precedence_and_no_mutation():
    dynamic = {("postgres", 12, None): _entry("postgres", 12, LifecycleStatus.AVAILABLE)}
    overrides = {("postgres", 12, None): _entry("postgres", 12, LifecycleStatus.EOL)}
    merged = merge_lifecycle(dynamic, overrides)
    assert merged[("postgres", 12, None)].status == LifecycleStatus.EOL
    # inputs unchanged
    assert dynamic[("postgres", 12, None)].status == LifecycleStatus.AVAILABLE


@st.composite
def lifecycle_maps(draw):
    keys = draw(st.lists(st.tuples(st.just("postgres"),
                                   st.integers(min_value=9, max_value=17)),
                         max_size=8))
    result = {}
    for (eng, major) in keys:
        status = draw(st.sampled_from(list(LifecycleStatus)))
        result[(eng, major, None)] = LifecycleEntry(eng, major, status=status)
    return result


@given(lifecycle_maps(), lifecycle_maps())
def test_idempotent_merge(dynamic, overrides):
    """Merging the same overrides again yields an equal result."""
    once = merge_lifecycle(dynamic, overrides)
    twice = merge_lifecycle(once, overrides)
    assert once == twice
