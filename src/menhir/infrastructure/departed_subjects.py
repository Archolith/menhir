"""Durable record of which namespace an item belonged to before it left the graph.

SQLite history rows are keyed by graph uuid and carry no namespace: ``merge_audit``,
``memory_revisions`` and the other sidecars only know the uuid. Once a node is merged,
deleted or reset out of the graph, that uuid can no longer be resolved to a silo, so a
namespace erase cannot find the history rows about it. This store is the missing lookup:
every in-scope path that deletes a node records ``uuid -> namespace`` BEFORE the delete --
in the journal's own transaction where there is one -- so a later erase can still say
which namespace the item belonged to.

Recording an item that then survives is harmless. The property that matters is the other
direction: no in-scope graph delete may commit unless the departing uuids were written
first.

Only identifiers are stored -- node uuids, namespace names, a closed kind label and a
timestamp. Memory text must never reach this table.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain import merge_snapshot as ms
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.telemetry import (
    connect_telemetry_db,
    default_telemetry_db_path,
)

#: The departing node itself.
KIND_NODE = "node"
#: A reserved twin uuid of a departing Episodic queue node.
KIND_TWIN = "twin"
#: The resolved episode uuid of a departing Episodic queue node.
KIND_RESOLVED_EPISODE = "resolved_episode"
#: A TEMPORAL reminder entity deleted with its todo.
KIND_REMINDER = "reminder"

_EPISODIC_LABEL = "Episodic"

_DDL = """
CREATE TABLE IF NOT EXISTS departed_subjects (
    subject_uuid TEXT NOT NULL,
    namespace    TEXT NOT NULL,
    kind         TEXT NOT NULL,
    recorded_at  TEXT NOT NULL,
    PRIMARY KEY (subject_uuid, namespace)
)
"""


@dataclass(frozen=True)
class Departure:
    """One item leaving the graph: its uuid, the namespace it belonged to and its kind."""

    subject_uuid: str
    namespace: str
    kind: str


def fence_key_from_properties(properties: Mapping[str, Any]) -> str:
    """The fence key of a node from its snapshot properties: the Python ``fence_key_cypher``.

    ``namespace`` wins over ``group_id`` whenever it is PRESENT, including blank: a blank
    non-null namespace maps to ``'default'`` and never falls through to ``group_id``, which
    is exactly what ``coalesce(n.namespace, n.group_id, '')`` does.
    """
    for name in ("namespace", "group_id"):
        value = properties.get(name)
        if value is not None:
            return normalize_namespace(value)
    return normalize_namespace(None)


def departures_for_node(
    subject_uuid: str,
    *,
    namespace: str,
    reserved_twin_uuids: Iterable[object] = (),
    resolved_episode_uuid: object = None,
) -> tuple[Departure, ...]:
    """The node itself plus every uuid a departing Episodic queue node names.

    Twins and the resolved episode take the QUEUE NODE's fence key, not one of their own:
    they are erased with it (or are usually gone from the graph already), so there is no
    other namespace to read and the rebuild recreates them in the queue node's silo.
    """
    key = normalize_namespace(namespace)
    out = [Departure(str(subject_uuid), key, KIND_NODE)]
    for twin in reserved_twin_uuids or ():
        if twin:
            out.append(Departure(str(twin), key, KIND_TWIN))
    if resolved_episode_uuid:
        out.append(Departure(str(resolved_episode_uuid), key, KIND_RESOLVED_EPISODE))
    return tuple(out)


def _departure_keys(props: Mapping[str, Any], fence_key: str) -> tuple[str, ...]:
    """The fence key, plus ``group_id``'s key when it names a different silo.

    A namespace erase selects a node either by raw ``group_id`` or by its silo key, so a
    node whose nonblank ``group_id`` disagrees with its fence key departs under both.
    """
    group_id = props.get("group_id")
    if props.get("namespace") is None or group_id is None or not str(group_id).strip():
        return (fence_key,)
    other = normalize_namespace(group_id)
    return (fence_key,) if other == fence_key else (fence_key, other)


def departures_from_node(
    subject_uuid: str,
    labels: Iterable[str],
    properties: Mapping[str, Any],
) -> tuple[Departure, ...]:
    """Departures for a node read as labels plus raw (decoded) properties.

    A node whose nonblank ``group_id`` names a different silo than its fence key departs
    under BOTH keys -- the fence key first, then ``normalize_namespace(group_id)`` --
    because a namespace erase selects it by either the raw ``group_id`` or the silo key.
    """
    props = properties or {}
    keys = _departure_keys(props, fence_key_from_properties(props))
    episodic = _EPISODIC_LABEL in tuple(labels or ())
    twins = (props.get("reserved_twin_uuids") or ()) if episodic else ()
    resolved = props.get("resolved_episode_uuid") if episodic else None
    return tuple(
        departure
        for key in keys
        for departure in departures_for_node(
            subject_uuid,
            namespace=key,
            reserved_twin_uuids=twins,
            resolved_episode_uuid=resolved,
        )
    )


def departures_from_snapshot_node(node: Mapping[str, Any]) -> tuple[Departure, ...]:
    """Departures for a node captured by ``capture_node_state`` (encoded snapshot form)."""
    decoded = ms.decode_node(dict(node))
    return departures_from_node(decoded["uuid"], decoded["labels"], decoded["properties"])


def departures_for_rows(rows: Iterable[Mapping[str, Any]]) -> list[Departure]:
    """Departures for rows already read with ``uuid``, ``fence_key`` and twin lineage.

    The orphan cleanups read those fields with one shared predicate, so both backends build
    their departures here. A row with no uuid or no fence key records nothing: a node that
    was not found is never guessed as ``'default'``.
    """
    departures: list[Departure] = []
    for row in rows:
        uuid = str(row.get("uuid") or "").strip()
        fence_key = str(row.get("fence_key") or "").strip()
        if not uuid or not fence_key:
            continue
        departures.extend(
            departures_for_node(
                uuid,
                namespace=fence_key,
                reserved_twin_uuids=row.get("reserved_twin_uuids") or (),
                resolved_episode_uuid=row.get("resolved_episode_uuid"),
            )
        )
    return departures


def departures_for_todo_rows(rows: Iterable[Mapping[str, Any]]) -> list[Departure]:
    """Departures for a todo delete's read: the Todo and each TEMPORAL reminder.

    Every row of the read names the Todo and, optionally, one linked reminder -- each under
    its OWN fence key, because a reminder may live in another silo. A row missing a uuid or
    a fence key records nothing for it, so a missing node is never guessed as ``'default'``.
    """
    found: dict[tuple[str, str], Departure] = {}
    for row in rows:
        for uuid_key, ns_key, kind in (
            ("todo_uuid", "todo_namespace", KIND_NODE),
            ("reminder_uuid", "reminder_namespace", KIND_REMINDER),
        ):
            subject_uuid = str(row.get(uuid_key) or "").strip()
            fence_key = str(row.get(ns_key) or "").strip()
            if subject_uuid and fence_key:
                found.setdefault(
                    (subject_uuid, fence_key), Departure(subject_uuid, fence_key, kind)
                )
    return list(found.values())


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create ``departed_subjects`` on ``conn`` if missing. Runs DDL; never commits."""
    conn.execute(_DDL)


def _insert(conn: sqlite3.Connection, rows: Sequence[tuple[str, str, str, str]]) -> int:
    cursor = conn.executemany(
        "INSERT OR IGNORE INTO departed_subjects "
        "(subject_uuid, namespace, kind, recorded_at) VALUES (?, ?, ?, ?)",
        rows,
    )
    return int(cursor.rowcount or 0)


def record_departures(
    departures: Iterable[Departure],
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | None = None,
) -> int:
    """Persist departing uuids with their namespaces and kinds; return rows inserted.

    ``INSERT OR IGNORE`` against ``(subject_uuid, namespace)``, so re-recording a retried
    delete adds no duplicate, and recording an item that then survives is harmless.

    Pass ``conn`` to enlist these rows in a caller-owned SQLite transaction: this then does
    NOT commit, does NOT run DDL and opens no other connection -- the caller readies the
    table (``ensure_schema`` / ``_ensure_ready``) and owns the transaction. Without ``conn``
    a connection is opened, the table readied and the rows committed here.
    """
    now = _utc_now_iso()
    rows: list[tuple[str, str, str, str]] = []
    for item in departures:
        subject_uuid = str(item.subject_uuid or "").strip()
        if not subject_uuid:
            continue
        rows.append(
            (
                subject_uuid,
                normalize_namespace(item.namespace),
                str(item.kind or KIND_NODE),
                now,
            )
        )
    if not rows:
        return 0
    if conn is not None:
        return _insert(conn, rows)
    with connect_telemetry_db(db_path or default_telemetry_db_path()) as connection:
        ensure_schema(connection)
        return _insert(connection, rows)


def fetch_departures(
    subject_uuid: str | None = None, *, db_path: Path | None = None
) -> list[dict[str, Any]]:
    """Rows recorded, optionally for one uuid, oldest first; empty when none were."""
    sql = "SELECT subject_uuid, namespace, kind, recorded_at FROM departed_subjects"
    params: tuple[Any, ...] = ()
    if subject_uuid is not None:
        sql += " WHERE subject_uuid = ?"
        params = (subject_uuid,)
    sql += " ORDER BY recorded_at ASC, subject_uuid ASC, namespace ASC"
    path = db_path or default_telemetry_db_path()
    if not Path(path).exists():
        return []
    with contextlib.closing(connect_telemetry_db(path)) as conn, conn:
        if not _has_table(conn, "departed_subjects"):
            return []
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def fetch_departed_uuids(conn: sqlite3.Connection, keys: Iterable[str]) -> set[str]:
    """Every recorded subject uuid whose namespace is one of ``keys``.

    A missing ``departed_subjects`` table reads as empty, like :func:`fetch_departures`;
    any other SQLite error propagates rather than masquerading as "no departures".
    """
    wanted = sorted({key for key in keys if isinstance(key, str) and key})
    if not wanted or not _has_table(conn, "departed_subjects"):
        return set()
    placeholders = ",".join("?" for _ in wanted)
    rows = conn.execute(
        "SELECT DISTINCT subject_uuid FROM departed_subjects "
        f"WHERE namespace IN ({placeholders})",
        wanted,
    ).fetchall()
    return {str(row[0]) for row in rows if row and row[0]}
