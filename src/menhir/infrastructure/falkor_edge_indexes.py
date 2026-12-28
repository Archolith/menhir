"""Rebuild FalkorDB's relationship indexes when an embedded database file is opened (FalkorDB#3512).

On falkordblite 0.11.0 a reloaded relationship index no longer finds edges that start or end at the
node with internal id 0, the first node ever stored. Indexes built after the load find them, but only
if every index kind of that relationship type was dropped first.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Mapping
from typing import Protocol

logger = logging.getLogger(__name__)

#: Fail if an index build reports no progress for this long; a large store has no fixed limit.
_STALL_S = 30.0
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KINDS = {"RANGE": "INDEX", "FULLTEXT": "FULLTEXT INDEX"}

#: ``{relationship type: {index kind: [property, ...]}}``
EdgeIndexes = dict[str, dict[str, list[str]]]


class _Result(Protocol):
    result_set: list[list[object]]


class _Graph(Protocol):
    def query(self, q: str) -> _Result: ...


class _Client(Protocol):
    def exists(self, *names: str) -> int: ...
    def get(self, name: str) -> bytes | str | None: ...
    def set(self, name: str, value: str) -> object: ...
    def delete(self, *names: str) -> object: ...


class _Database(Protocol):
    client: _Client

    def select_graph(self, graph_id: str) -> _Graph: ...


def _plan_key(database: str) -> str:
    return f"menhir:internal:edge-index-rebuild:v1:{database}"


def _current(graph: _Graph) -> EdgeIndexes:
    rows = graph.query(
        "CALL db.indexes() YIELD label, types, entitytype "
        "WHERE entitytype = 'RELATIONSHIP' RETURN label, types"
    ).result_set
    found: EdgeIndexes = {}
    for label, types in rows:
        if not isinstance(types, Mapping):
            raise RuntimeError("Falkor reported a relationship index in an unknown form")
        if {kind for kinds in types.values() for kind in kinds} - _KINDS.keys():
            # Menhir creates no such index. Dropping what cannot be created again is worse.
            logger.warning("Leaving the %s indexes as loaded: unknown index kind", label)
            continue
        if not all(_NAME.fullmatch(str(name)) for name in (label, *types)):
            # Checked before anything is dropped: failing later would fail every open.
            logger.warning("Leaving the %r indexes as loaded: unsupported name", label)
            continue
        found[str(label)] = {
            kind: sorted(str(prop) for prop, kinds in types.items() if kind in kinds)
            for kind in _KINDS
        }
    return found


def _merge(saved: EdgeIndexes, current: EdgeIndexes) -> EdgeIndexes:
    return {
        label: {
            kind: sorted(
                {*saved.get(label, {}).get(kind, []), *current.get(label, {}).get(kind, [])}
            )
            for kind in _KINDS
        }
        for label in sorted(saved.keys() | current.keys())
    }


def _wait_until_built(graph: _Graph) -> None:
    progress: list[object] | None = None
    deadline = time.monotonic() + _STALL_S
    while True:
        statuses: list[object] = [
            row[0]
            for row in graph.query(
                "CALL db.indexes() YIELD status, entitytype "
                "WHERE entitytype = 'RELATIONSHIP' RETURN status"
            ).result_set
        ]
        if all(status == "OPERATIONAL" for status in statuses):
            return
        if statuses != progress:
            progress, deadline = statuses, time.monotonic() + _STALL_S
        elif time.monotonic() >= deadline:
            raise RuntimeError("Falkor relationship indexes did not finish building")
        time.sleep(0.02)


def rebuild_edge_indexes(db: _Database, database: str) -> int:
    """Drop and re-create every relationship index; return how many types were rebuilt.

    Call only while this process holds the file lock and no other client is connected: a write that
    overlaps an index build can crash the embedded server. The plan is stored in the same file before
    the first drop, so if the process stops midway the next open still knows what to create.
    """
    # Querying a graph that does not exist would create it, and a new file must stay empty.
    if not db.client.exists(database):
        return 0
    graph = db.select_graph(database)
    key = _plan_key(database)
    current = _current(graph)
    stored = db.client.get(key)
    plan = _merge(json.loads(stored) if stored else {}, current)
    if not plan:
        return 0
    started = time.monotonic()
    db.client.set(key, json.dumps(plan))
    for label, kinds in current.items():
        for kind, properties in kinds.items():
            for prop in properties:
                graph.query(f"DROP {_KINDS[kind]} FOR ()-[e:{label}]-() ON (e.{prop})")
    for label, kinds in plan.items():
        for kind, properties in kinds.items():
            if properties:
                columns = ", ".join(f"e.{prop}" for prop in properties)
                graph.query(f"CREATE {_KINDS[kind]} FOR ()-[e:{label}]-() ON ({columns})")
    _wait_until_built(graph)
    db.client.delete(key)
    logger.info(
        "Rebuilt the indexes of %d relationship types in %.1f s", len(plan), time.monotonic() - started
    )
    return len(plan)
