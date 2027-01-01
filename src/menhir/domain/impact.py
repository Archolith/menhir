"""Bounded reverse reachability over caller-to-dependency evidence."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Protocol


@dataclass(frozen=True)
class Reference:
    caller: str
    dependency: str
    relation: str
    mapped: bool = True
    usable: bool = True


class ImpactAdapter(Protocol):
    """A single scoped snapshot. Include unanchored intermediaries in incoming()."""

    scope: str
    revision: str
    gaps: list[str]

    def contains(self, key: str) -> bool: ...

    def incoming(self, keys: Sequence[str], limit: int) -> Iterable[Reference]: ...

    def unchanged(self) -> bool: ...


class SnapshotAdapter:
    """For trusted in-memory exports. Include isolated keys explicitly."""

    def __init__(
        self,
        *,
        scope: str,
        revision: str,
        keys: Iterable[str],
        references: Iterable[Reference],
        complete: bool = False,
    ) -> None:
        self.scope = scope
        self.revision = revision
        self.gaps = [] if complete and revision else ["incomplete snapshot"]
        self._keys = set(keys)
        self._by_target: dict[str, list[Reference]] = defaultdict(list)
        for edge in references:
            if edge.caller not in self._keys or edge.dependency not in self._keys:
                raise ValueError("Reference outside the declared snapshot")
            self._by_target[edge.dependency].append(edge)

    def contains(self, key: str) -> bool:
        return key in self._keys

    def incoming(self, keys: Sequence[str], limit: int) -> Iterable[Reference]:
        return islice((e for key in keys for e in self._by_target[key]), limit)

    def unchanged(self) -> bool:
        return True


def reverse_impact(
    adapter: ImpactAdapter,
    target: str,
    *,
    depth: int = 8,
    nodes: int = 5000,
    edges: int = 20000,
    examples: int = 10,
) -> dict:
    """Report one shortest witness per sampled mapped caller. Never count self."""
    if min(depth, nodes, edges, examples) < 1:
        raise ValueError("Impact limits must be positive")
    limits = {"depth": depth, "nodes": nodes, "edges": edges, "examples": examples}
    base = {
        "scope": adapter.scope,
        "revision": adapter.revision,
        "target": target,
        "limits": limits,
    }
    if not adapter.contains(target):
        return dict(base, status="unavailable", gaps=["target missing", *adapter.gaps])

    seen = {target}
    parents: dict[str, Reference] = {}
    frontier = [target]
    gaps: list[str] = []
    skipped = False
    witnesses = []
    count = direct = examined = 0
    for distance in range(1, depth + 2):
        if not frontier or gaps:
            break
        allowed = set(frontier)
        following = []
        budget = edges - examined
        for ref in islice(adapter.incoming(frontier, budget + 1), budget + 1):
            if examined == edges:
                gaps.append("edge limit")
                break
            examined += 1
            if ref.dependency not in allowed:
                raise ValueError(
                    "Adapter returned an edge outside the requested frontier"
                )
            if not ref.usable:
                skipped = True
                continue
            if ref.caller in seen:
                continue
            if distance > depth or len(seen) >= nodes:
                gaps.append("depth limit" if distance > depth else "node limit")
                break
            seen.add(ref.caller)
            following.append(ref.caller)
            parents[ref.caller] = ref
            if not ref.mapped:
                continue
            count += 1
            direct += int(distance == 1)
            if len(witnesses) < examples:
                path = []
                key = ref.caller
                while key != target:
                    hop = parents[key]
                    path.append(
                        {"key": key, "mapped": hop.mapped, "relation": hop.relation}
                    )
                    key = hop.dependency
                witnesses.append(
                    {"caller": ref.caller, "distance": distance, "path": path}
                )
        frontier = following
    if not adapter.unchanged():
        return dict(
            base, status="unavailable", gaps=["evidence changed during traversal"]
        )
    if skipped:
        gaps.append("stale or pending references skipped")
    gaps = list(dict.fromkeys([*adapter.gaps, *gaps]))
    return dict(
        base,
        status="partial" if gaps else "complete",
        gaps=gaps,
        count=count,
        direct=direct,
        visited=len(seen),
        examined=examined,
        witnesses=witnesses,
        omitted=count - len(witnesses),
    )
