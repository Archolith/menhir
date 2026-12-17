"""Dormant counting-only target planning for the default-silo cutover."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from menhir.domain.namespace import effective_memory_namespace


@dataclass(frozen=True)
class CountingScopeCandidate:
    """A discovery candidate with independently verified persisted ownership.

    Verification belongs to the future producer. The marker is not evidence
    on its own; do not set it from a requested scope, a legacy normalized
    selector result, or a guess from a missing stamp.
    """

    namespace: object
    owner_verified: bool = False


@dataclass(frozen=True)
class CountingTargetPlan:
    """Logical job names only; no lease, cursor, credential or graph operations."""

    targets: tuple[str, ...]
    pending_only: frozenset[str]
    used_override: bool


def _logical_target(value: object) -> str | None:
    # A literal blank is a known alias only at this concrete, internal seam.
    # Absent ownership and global markers cannot be used as jobs. Named scopes
    # are exact, including case and valid internal spaces.
    if type(value) is not str or value == "*" or (value and not value.isprintable()):
        return None
    return effective_memory_namespace(value)


def _verified_targets(
    candidates: Iterable[CountingScopeCandidate], seen: set[str],
) -> Iterator[str]:
    for candidate in candidates:
        if candidate.owner_verified is not True:
            continue
        namespace = _logical_target(candidate.namespace)
        if namespace is None or namespace in seen:
            continue
        seen.add(namespace)
        yield namespace


def _take_targets(
    candidates: Iterable[CountingScopeCandidate], seen: set[str], limit: int,
) -> tuple[str, ...]:
    # The bound is consumed first. At zero or after the last slot, do not
    # advance the candidate producer (which might be lazy). Unlike islice,
    # range accepts the full nonnegative int contract without preallocating.
    return tuple(target for _, target in zip(range(limit), _verified_targets(candidates, seen), strict=False))



def plan_counting_targets(
    *,
    namespaces: list[str] | tuple[str, ...] | None,
    max_namespaces: int,
    pre_cap_dirty: Iterable[CountingScopeCandidate] = (),
    pre_cap_pending: Iterable[CountingScopeCandidate] = (),
) -> CountingTargetPlan:
    """Select at most one job per logical silo, preferring dirty to pending work.

    The ordered discovery inputs must not be capped by raw stamp before this
    planner: a dropped named candidate cannot be recovered here. Supply pending
    only if the caller's existing match policy allows it. This helper is not
    wired into the scheduler and does not choose which graph records qualify.

    An explicit override (including an empty list) bypasses discovery and its
    cap. Keep first-seen valid targets, without treating an invalid override
    entry as omitted. The default logical job still uses the existing
    `default` name; selecting it does not change any physical keys.
    """
    if namespaces is not None:
        if type(namespaces) not in (list, tuple):
            raise TypeError("counting namespace overrides must be a list or tuple")
        targets = tuple(dict.fromkeys(
            namespace for value in namespaces if (namespace := _logical_target(value)) is not None
        ))
        return CountingTargetPlan(targets, frozenset(), used_override=True)

    if type(max_namespaces) is not int or max_namespaces < 0:
        raise ValueError("counting target cap must be a nonnegative integer")

    seen: set[str] = set()
    dirty = _take_targets(pre_cap_dirty, seen, max_namespaces)
    pending = _take_targets(pre_cap_pending, seen, max_namespaces - len(dirty))
    return CountingTargetPlan(dirty + pending, frozenset(pending), used_override=False)
