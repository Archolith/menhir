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

    walk = _Traversal(target, limits)
    frontier = [target]
    for distance in range(1, depth + 2):
        if not frontier or walk.stop:
            break
        frontier = walk.expand(adapter, frontier, distance)
    if not adapter.unchanged():
        return dict(
            base, status="unavailable", gaps=["evidence changed during traversal"]
        )
    gaps = list(dict.fromkeys([*adapter.gaps, *walk.gaps]))
    return dict(
        base,
        status="partial" if gaps else "complete",
        gaps=gaps,
        count=walk.count,
        direct=walk.direct,
        visited=len(walk.seen),
        examined=walk.examined,
        witnesses=walk.witnesses,
        omitted=walk.count - len(walk.witnesses),
    )


class _Traversal:
    """Per-query breadth-first state. Keep the first (shortest) parent only."""

    def __init__(self, target: str, limits: dict[str, int]) -> None:
        self.target = target
        self.limits = limits
        self.seen = {target}
        self.parents: dict[str, Reference] = {}
        self.gaps: list[str] = []
        self.stop = False
        self.witnesses: list[dict] = []
        self.count = self.direct = self.examined = 0

    def expand(
        self, adapter: ImpactAdapter, frontier: list[str], distance: int
    ) -> list[str]:
        allowed = set(frontier)
        following = []
        # Probe one extra reference to distinguish a cut from an exact fit.
        take = self.limits["edges"] - self.examined + 1
        for ref in islice(adapter.incoming(frontier, take), take):
            if self.examined == self.limits["edges"]:
                self.truncate("edge limit")
                break
            self.examined += 1
            if ref.dependency not in allowed:
                raise ValueError(
                    "Adapter returned an edge outside the requested frontier"
                )
            if not ref.usable:
                if not self.gaps:
                    self.gaps.append("stale or pending references skipped")
                continue
            if ref.caller in self.seen:
                continue
            if distance > self.limits["depth"]:
                self.truncate("depth limit")
                break
            if len(self.seen) >= self.limits["nodes"]:
                self.truncate("node limit")
                break
            following.append(ref.caller)
            self.visit(ref, distance)
        return following

    def truncate(self, reason: str) -> None:
        self.stop = True
        self.gaps.append(reason)

    def visit(self, ref: Reference, distance: int) -> None:
        self.seen.add(ref.caller)
        self.parents[ref.caller] = ref
        if not ref.mapped:
            return
        self.count += 1
        self.direct += int(distance == 1)
        if len(self.witnesses) >= self.limits["examples"]:
            return
        path = []
        key = ref.caller
        while key != self.target:
            hop = self.parents[key]
            path.append({"key": key, "mapped": hop.mapped, "relation": hop.relation})
            key = hop.dependency
        self.witnesses.append(
            {"caller": ref.caller, "distance": distance, "path": path}
        )
