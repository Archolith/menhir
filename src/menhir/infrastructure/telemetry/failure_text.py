"""Failure-record text that a memory erase clears by namespace (#895).

A failed extraction of message B stores the error text, the model's reply and a traceback under B's
uuid. The model may have been shown an older message A as context, so that text can quote A, and an
erase of A never reaches a row keyed by B. Each row therefore stores the namespace and the erase
epoch read before the extraction loaded anything. An erase that finished at epoch E clears every row
of its namespace that was not read at E, and raises a floor so that a row written later by an
extraction that started before E is stored without its text.

The row itself stays: when it failed, at which stage, its classification and its error type.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.telemetry.helpers import add_column_if_missing

FLOOR_TABLE = "failure_text_floor"
_TRIGGER = "trg_failure_text_floor"

_HAS_TEXT = (
    f"(error NOT IN ('', '{ERASED_MARKER}') OR (details_json IS NOT NULL AND details_json <> ''))"
)
_BLANK_FAILURE = f"UPDATE failure_events SET error = '{ERASED_MARKER}', details_json = NULL"

_DROP_ERROR_KEY = (
    "SET details_json = CASE WHEN json_valid(details_json) "
    "THEN json_remove(details_json, '$.error') END"
)

#: Rows with no stored namespace that can carry extraction text, each with the update that drops it.
#: Before the column existed the retry job copied the text from the graph, and two lifecycle events
#: and the failed model call repeated it. The writers now store a fixed label in those places.
_UNPLACED = (
    (
        "failure_events",
        f"namespace IS NULL AND operation = 'episode_enrichment' AND {_HAS_TEXT}",
        _BLANK_FAILURE,
    ),
    (
        "failure_events",
        "namespace IS NULL AND operation = 'scheduler_retry_failed_enrichments' "
        f"AND error NOT IN ('', '{ERASED_MARKER}') AND error IS NOT error_type",
        f"UPDATE failure_events SET error = '{ERASED_MARKER}'",
    ),
    (
        "lifecycle_events",
        "event IN ('episode_failed', 'circuit_breaker_requeue') "
        "AND details_json LIKE '%\"error\":%'",
        f"UPDATE lifecycle_events {_DROP_ERROR_KEY}",
    ),
    (
        "episode_task_events",
        "details_json LIKE '%\"error\":%'",
        f"UPDATE episode_task_events {_DROP_ERROR_KEY}",
    ),
)


class UnplacedRow(NamedTuple):
    table: str
    row_id: int
    episode_uuid: str


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _unplaced(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """The ``_UNPLACED`` entries whose table exists in this sidecar."""
    return [entry for entry in _UNPLACED if _columns(conn, entry[0])]


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Add the columns, the floor and the trigger that drops the text of a row read below it."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {FLOOR_TABLE} "
        "(namespace TEXT PRIMARY KEY, epoch INTEGER NOT NULL)"
    )
    existing = _columns(conn, "failure_events")
    if not existing:
        return
    add_column_if_missing(conn, "failure_events", "namespace", "TEXT", existing)
    add_column_if_missing(conn, "failure_events", "gate_epoch", "INTEGER", existing)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_failure_events_namespace "
        "ON failure_events (namespace, gate_epoch)"
    )
    conn.execute(
        f"CREATE TRIGGER IF NOT EXISTS {_TRIGGER} AFTER INSERT ON failure_events "
        f"WHEN EXISTS (SELECT 1 FROM {FLOOR_TABLE} f WHERE f.namespace = NEW.namespace "
        "AND COALESCE(NEW.gate_epoch, -1) < f.epoch) "
        f"BEGIN {_BLANK_FAILURE} WHERE id = NEW.id; END"
    )


def unplaced_rows(conn: sqlite3.Connection) -> list[UnplacedRow]:
    """The failure text with no stored namespace. Scans whole tables: call it with no write open."""
    return [
        UnplacedRow(table, int(row[0]), str(row[1] or ""))
        for table, predicate, _blank in _unplaced(conn)
        for row in conn.execute(f"SELECT id, episode_uuid FROM {table} WHERE {predicate}")
    ]


def clear_failure_text(
    conn: sqlite3.Connection, key_epochs: Mapping[str, int], *, unplaced: Iterable[UnplacedRow]
) -> int:
    """Clear the failure text of each namespace and refuse late text; return the rows cleared.

    ``key_epochs`` gives each namespace's epoch after the graph delete. ``unplaced`` names the rows
    with no stored namespace to clear with them. The caller commits.
    """
    if not key_epochs:
        return 0
    cleared = 0
    placed = {"namespace", "gate_epoch"} <= _columns(conn, "failure_events")
    for namespace, epoch in sorted(key_epochs.items()):
        conn.execute(
            f"INSERT INTO {FLOOR_TABLE} (namespace, epoch) VALUES (?, ?) "
            "ON CONFLICT(namespace) DO UPDATE SET epoch = MAX(epoch, excluded.epoch)",
            (namespace, int(epoch)),
        )
        if placed:
            # Not only lower epochs: a graph restored under a kept sidecar restarts at a low epoch.
            cleared += conn.execute(
                f"{_BLANK_FAILURE} WHERE namespace = ? AND gate_epoch IS NOT ? AND {_HAS_TEXT}",
                (namespace, int(epoch)),
            ).rowcount
    ids: dict[str, list[int]] = {}
    for row in unplaced:
        ids.setdefault(row.table, []).append(row.row_id)
    for table, predicate, blank in _unplaced(conn):
        if table in ids:
            cleared += conn.execute(
                f"{blank} WHERE id IN (SELECT value FROM json_each(?)) AND {predicate}",
                (json.dumps(ids[table]),),
            ).rowcount
    return cleared


def departed_namespaces(conn: sqlite3.Connection, op_id: str) -> set[str]:
    """The namespaces this erase's targets were recorded leaving before it ran."""
    if not _columns(conn, "departed_subjects"):
        return set()
    rows = conn.execute(
        "SELECT DISTINCT d.namespace FROM departed_subjects d JOIN erasure_subjects s "
        "ON s.subject_value = d.subject_uuid WHERE s.op_id = ? AND s.subject_type = 'NODE_UUID'",
        (op_id,),
    ).fetchall()
    return {str(row[0]) for row in rows if row[0]}


__all__ = [
    "FLOOR_TABLE",
    "UnplacedRow",
    "clear_failure_text",
    "departed_namespaces",
    "ensure_schema",
    "unplaced_rows",
]
