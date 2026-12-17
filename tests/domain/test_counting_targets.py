"""Exercise counting target selection without invoking the scheduler or graph."""

from __future__ import annotations

from collections.abc import Iterator
from sys import maxsize
from typing import Any

import pytest

from menhir.domain.counting_targets import CountingScopeCandidate, CountingTargetPlan, plan_counting_targets
from menhir.domain.namespace import DEFAULT_NAMESPACE

pytestmark = pytest.mark.unit


def _verified(*scopes: object) -> tuple[CountingScopeCandidate, ...]:
    return tuple(CountingScopeCandidate(scope, owner_verified=True) for scope in scopes)


def _do_not_scan() -> Iterator[CountingScopeCandidate]:
    raise AssertionError("unneeded discovery must not be consumed")
    yield  # pragma: no cover - the failure should occur only if this iterator is read


@pytest.mark.parametrize("first,second", [("", "default"), ("default", "")])
def test_default_aliases_consume_one_slot_before_the_cap(first: str, second: str) -> None:
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=2,
        pre_cap_pending=_verified(first, second, "NamedProject", "LaterProject"),
    ) == CountingTargetPlan(
        (DEFAULT_NAMESPACE, "NamedProject"),
        frozenset({DEFAULT_NAMESPACE, "NamedProject"}),
        used_override=False,
    )


def test_dirty_priority_and_pending_only_accounting_survive_alias_overlap() -> None:
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=4,
        pre_cap_dirty=_verified("DirtyFirst", "", "default"),
        pre_cap_pending=_verified("default", "DirtyFirst", "Project", "project", "Later"),
    ) == CountingTargetPlan(
        ("DirtyFirst", DEFAULT_NAMESPACE, "Project", "project"),
        frozenset({"Project", "project"}),
        used_override=False,
    )


def test_unknown_ownership_and_nonconcrete_scopes_do_not_consume_slots() -> None:
    unchecked = (
        CountingScopeCandidate(None),
        CountingScopeCandidate(""),
        CountingScopeCandidate("default"),
        CountingScopeCandidate("Unverified"),
        CountingScopeCandidate("AnotherUnverified", owner_verified=1),  # type: ignore[arg-type]
    )
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=2,
        pre_cap_dirty=unchecked + _verified(None, "*", " ", " padded ", "bad\0scope"),
        pre_cap_pending=unchecked + _verified("Wide Blue", "Default", "default"),
    ) == CountingTargetPlan(
        ("Wide Blue", "Default"), frozenset({"Wide Blue", "Default"}), used_override=False,
    )


def test_explicit_overrides_keep_first_seen_names_without_discovery_or_cap() -> None:
    assert plan_counting_targets(
        namespaces=["Blue", "", "blue", "default", "Blue", " padded ", "*", " ", "Wide Blue"],
        max_namespaces=1,
        pre_cap_dirty=_do_not_scan(),
        pre_cap_pending=_do_not_scan(),
    ) == CountingTargetPlan(
        ("Blue", DEFAULT_NAMESPACE, "blue", "Wide Blue"), frozenset(), used_override=True,
    )


@pytest.mark.parametrize("namespaces", [[], ()])
def test_an_explicit_empty_override_never_becomes_discovery(namespaces: list[str] | tuple[str, ...]) -> None:
    assert plan_counting_targets(
        namespaces=namespaces,
        max_namespaces=3,
        pre_cap_dirty=_do_not_scan(),
        pre_cap_pending=_do_not_scan(),
    ) == CountingTargetPlan((), frozenset(), used_override=True)


def test_an_invalid_override_entry_does_not_fall_back_to_discovery() -> None:
    overrides: Any = [None, 1, "*", " "]
    assert plan_counting_targets(
        namespaces=overrides,
        max_namespaces=3,
        pre_cap_dirty=_do_not_scan(),
        pre_cap_pending=_do_not_scan(),
    ) == CountingTargetPlan((), frozenset(), used_override=True)
    with pytest.raises(TypeError, match="overrides"):
        plan_counting_targets(namespaces="Blue", max_namespaces=3, pre_cap_dirty=_do_not_scan())


def test_zero_cap_and_saturated_dirty_plan_do_not_read_pending() -> None:
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=0,
        pre_cap_dirty=_do_not_scan(),
        pre_cap_pending=_do_not_scan(),
    ) == CountingTargetPlan((), frozenset(), used_override=False)
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=1,
        pre_cap_dirty=_verified(""),
        pre_cap_pending=_do_not_scan(),
    ) == CountingTargetPlan((DEFAULT_NAMESPACE,), frozenset(), used_override=False)


@pytest.mark.parametrize("cap", [-1, True])
def test_invalid_discovery_caps_fail_before_consuming_candidates(cap: Any) -> None:
    with pytest.raises(ValueError, match="cap"):
        plan_counting_targets(
            namespaces=None, max_namespaces=cap, pre_cap_dirty=_do_not_scan(), pre_cap_pending=_do_not_scan(),
        )

def test_large_numeric_cap_does_not_hide_verified_options() -> None:
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=maxsize + 1,
        pre_cap_dirty=_verified("", "Manufacturing"),
        pre_cap_pending=_verified("default", "Wide Blue"),
    ) == CountingTargetPlan(
        (DEFAULT_NAMESPACE, "Manufacturing", "Wide Blue"), frozenset({"Wide Blue"}), used_override=False,
    )


def test_unverified_dirty_alias_does_not_hide_verified_pending_work() -> None:
    assert plan_counting_targets(
        namespaces=None,
        max_namespaces=2,
        pre_cap_dirty=(CountingScopeCandidate(""), *_verified("Manufacturing")),
        pre_cap_pending=_verified("default", "Manufacturing", "Other"),
    ) == CountingTargetPlan(
        ("Manufacturing", DEFAULT_NAMESPACE), frozenset({DEFAULT_NAMESPACE}), used_override=False,
    )


def test_passing_the_cap_does_not_advance_either_input_stream() -> None:
    def one_candidate() -> Iterator[CountingScopeCandidate]:
        yield from _verified("")
        raise AssertionError("discovery advanced after filling the only slot")

    for dirty, pending in ((one_candidate(), _do_not_scan()), ((), one_candidate())):
        result = plan_counting_targets(namespaces=None, max_namespaces=1, pre_cap_dirty=dirty, pre_cap_pending=pending)
        assert result.targets == (DEFAULT_NAMESPACE,)
