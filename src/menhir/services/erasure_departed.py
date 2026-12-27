"""The history a namespace erase must purge for items that already left that namespace (#895).

An item's sidecar history is keyed by its graph uuid, never by namespace. Once the node has
left the graph, only the durable ``departed_subjects`` record (and the backfill from older
journal/merge-audit rows) still ties that uuid to the namespace it belonged to. This module
collects those uuids for one namespace erase, after checking they really are gone: an item
still live in the graph outside the erased members keeps its history.

The collection is a read of the sidecar plus graph liveness/reservation queries only. It never
opens a SQLite write transaction across those graph calls, so a concurrent claim heartbeat can
still write the same file; the backfill writer commits one short transaction per page.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.departed_subjects import fetch_departed_uuids
from menhir.infrastructure.departed_subjects_backfill import (
    backfill_departures,
    read_all_departures,
)

__all__ = ["departed_for_namespace", "namespace_erase_keys"]


class DepartedGraphQueries(Protocol):
    """The two graph reads the departed-history check makes, and nothing else."""

    def live_node_uuids(self, uuids: list[str]) -> set[str] | None: ...

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> Iterable[str] | None: ...


def namespace_erase_keys(group_id: str, namespace: str | None) -> tuple[str, ...]:
    """The normalized namespace keys a namespace erase covers: the group, and its scope."""
    keys = [normalize_namespace(group_id)]
    if namespace is not None:
        scoped = normalize_namespace(namespace)
        if scoped not in keys:
            keys.append(scoped)
    return tuple(keys)


def departed_for_namespace(
    graph_adapter: DepartedGraphQueries,
    db_path: Path,
    group_id: str,
    namespace: str | None,
    *,
    member_uuids: Iterable[str] = (),
    dry_run: bool = False,
) -> set[str]:
    """Departed uuids whose sidecar history this namespace erase must purge.

    The set is the departures recorded for the erase's namespace keys, union the twin and
    resolved-episode uuids reserved by the namespace's Episodic nodes, minus this erase's
    ``NODE_UUID`` member uuids and minus every uuid still live in the graph. ``dry_run`` reads
    the same sources without writing anything (no backfill, no table creation).
    """
    keys = namespace_erase_keys(group_id, namespace)
    recorded = _recorded_departed(db_path, keys, dry_run=dry_run)
    reserved = _reserved_uuids(graph_adapter, group_id, namespace)
    members = {str(uuid) for uuid in member_uuids if uuid}
    candidates = (recorded | reserved) - members
    if not candidates:
        return set()
    live = graph_adapter.live_node_uuids(sorted(candidates))
    if live is None:
        raise TypeError("live_node_uuids returned no result")
    return candidates - {str(uuid) for uuid in live if uuid}


def _recorded_departed(
    db_path: Path, keys: tuple[str, ...], *, dry_run: bool
) -> set[str]:
    if dry_run:
        key_set = set(keys)
        scanned = {
            str(item.subject_uuid)
            for batch in read_all_departures(db_path)
            for item in batch
            if normalize_namespace(item.namespace) in key_set
        }
        return scanned | _read_departed_uuids(db_path, keys)
    backfill_departures(db_path)
    return _read_departed_uuids(db_path, keys)


def _read_departed_uuids(db_path: Path, keys: tuple[str, ...]) -> set[str]:
    path = Path(db_path)
    if not path.exists():
        return set()
    conn = sqlite3.connect(path)
    try:
        return fetch_departed_uuids(conn, keys)
    finally:
        conn.close()


def _reserved_uuids(
    graph_adapter: DepartedGraphQueries, group_id: str, namespace: str | None
) -> set[str]:
    reserved = graph_adapter.namespace_reserved_episode_uuids(
        group_id, namespace=namespace
    )
    return {str(uuid) for uuid in (reserved or ()) if uuid}
