"""Scope, state table and SQL for the one-time clear of unmatched history text (#895, PR 3).

The SQLite sidecar keeps history text about items that have left the graph: field revisions,
lifecycle notes, pending actions, failure payloads and closed journal snapshots. Most of it is
still accounted for -- the item is live or reserved in the graph, recorded in
``departed_subjects`` for a later namespace erase, named by an erasure subject, or the subject
of a journal row that can still resume. This module declares, as data, WHICH columns hold that
text and HOW a row's subjects are read; ``menhir.services.unmatched_history_clear`` orchestrates
the clear.

The clear is irreversible and runs unattended on every install, so every declaration here is
conservative: a value that is not a readable uuid, a time that cannot be compared, a row that
names one live item among dead ones, and every kind of undo data are KEPT. Nothing here rewrites
a row on its own: it offers the reads and the guarded writes the executor asks for.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.departed_subjects_backfill import (
    DECAY_DELETE,
    ENTITY_DELETE,
    SESSION_TTL_DELETE,
)
from menhir.infrastructure.graph_operations_graph_step import lenient_text
from menhir.infrastructure.telemetry.erasure_inventory import GRAPH_OPS_TERMINAL_STATES

#: Journal operation kinds whose snapshot is a plain delete: the node is gone, never merged.
DELETE_OPERATION_KINDS: tuple[str, ...] = (
    ENTITY_DELETE,
    SESSION_TTL_DELETE,
    DECAY_DELETE,
)

#: Journal states an operation never leaves, so its snapshot is not undo data for a live saga.
TERMINAL_OPERATION_STATES: tuple[str, ...] = GRAPH_OPS_TERMINAL_STATES

#: Largest number of values bound in one SQLite IN list or sent in one graph call.
CHUNK_SIZE = 500

#: The row's single key column must hold a uuid; NULL or non-uuid text keeps the row.
KEY_SINGLE = "single"
#: Every NON-NULL key column must hold a uuid; a NULL key is not considered at all.
KEY_OPTIONAL = "optional"
#: The row's subjects are its ``graph_operation_subjects`` rows (plus ``target_uuid``).
KEY_SUBJECTS = "subjects"


@dataclass(frozen=True)
class HandledTable:
    """One source table whose unmatched history columns the clear may blank.

    Attributes:
        table: The sidecar table.
        content_columns: The columns this clear may blank.
        key_columns: Columns holding a subject uuid; the guarded UPDATE re-checks each one.
        time_columns: Columns the freshness rule reads; the guarded UPDATE re-checks each one.
        anchor_column: The created/recorded column the graph-age guard compares.
        key_shape: How the row's keys prove it unmatched (one of the ``KEY_*`` constants).
        decision_columns: Extra columns read for the decision and never rewritten.
        guard_columns: Columns the guarded UPDATE re-checks beyond keys and times.
        update_predicates: Fixed SQL predicates the guarded UPDATE must still match.
    """

    table: str
    content_columns: tuple[str, ...]
    key_columns: tuple[str, ...]
    time_columns: tuple[str, ...]
    anchor_column: str
    key_shape: str
    decision_columns: tuple[str, ...] = ()
    guard_columns: tuple[str, ...] = ()
    update_predicates: tuple[str, ...] = ()


def _sql_literals(values: Sequence[str]) -> str:
    """The fixed declared values as a comma-separated SQL literal list (never caller text)."""
    return ", ".join(f"'{value}'" for value in values)


MEMORY_REVISIONS = HandledTable(
    table="memory_revisions",
    content_columns=("old_value", "new_value"),
    key_columns=("node_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

LIFECYCLE_ACTIONS = HandledTable(
    table="lifecycle_actions",
    content_columns=("notes",),
    key_columns=("node_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

# ``failed_at`` is NULL until the action fails, so it is a present-time-only column: the row is
# still eligible on ``created_at`` alone, and a late ``failed_at`` keeps it.
PENDING_ACTIONS = HandledTable(
    table="pending_actions",
    content_columns=("context", "failure_reason"),
    key_columns=("node_uuid", "source_uuid"),
    time_columns=("created_at", "failed_at"),
    anchor_column="created_at",
    key_shape=KEY_OPTIONAL,
)

FAILURE_EVENTS = HandledTable(
    table="failure_events",
    content_columns=("details_json", "error"),
    key_columns=("episode_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

EPISODE_TASK_EVENTS = HandledTable(
    table="episode_task_events",
    content_columns=("details_json",),
    key_columns=("episode_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

LIFECYCLE_EVENTS = HandledTable(
    table="lifecycle_events",
    content_columns=("details_json",),
    key_columns=("episode_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

LLM_USAGE_EVENTS = HandledTable(
    table="llm_usage_events",
    content_columns=("provider_usage_json", "error"),
    key_columns=("episode_uuid",),
    time_columns=("recorded_at",),
    anchor_column="recorded_at",
    key_shape=KEY_SINGLE,
)

# Only a delete-kind operation in a terminal state has no undo work left: a PREPARED row still
# replays its snapshot and a NEEDS_REVIEW row is an open question. The subjects are re-read
# inside the write transaction, so a subject added after the graph answer keeps the row.
GRAPH_OPERATIONS = HandledTable(
    table="graph_operations",
    content_columns=("before_snapshot_json", "last_error"),
    key_columns=("target_uuid",),
    time_columns=("created_at", "updated_at"),
    anchor_column="created_at",
    key_shape=KEY_SUBJECTS,
    decision_columns=("op_id", "operation_kind", "state"),
    guard_columns=("op_id",),
    update_predicates=(
        f"operation_kind IN ({_sql_literals(DELETE_OPERATION_KINDS)})",
        f"state IN ({_sql_literals(TERMINAL_OPERATION_STATES)})",
    ),
)

#: Every source table the clear reads, in the order it pages them.
HANDLED_TABLES: tuple[HandledTable, ...] = (
    MEMORY_REVISIONS,
    LIFECYCLE_ACTIONS,
    PENDING_ACTIONS,
    FAILURE_EVENTS,
    EPISODE_TASK_EVENTS,
    LIFECYCLE_EVENTS,
    LLM_USAGE_EVENTS,
    GRAPH_OPERATIONS,
)

#: Tables a decision reads besides the handled ones. A missing one is a failure: it would make
#: a row look unmatched for want of evidence, and this clear cannot be undone.
LOOKUP_TABLES: tuple[str, ...] = (
    "departed_subjects",
    "erasure_subjects",
    "graph_operation_subjects",
    "merge_audit",
)

#: The marker table the departed-subjects backfill writes when it has finished.
BACKFILL_MARKER_TABLE = "departed_subjects_backfill"

_NOT_HANDLED_UNDO = "kept undo data: an unmerge or split undo still needs this snapshot"
_NOT_HANDLED_KEYED = "reachable by namespace or session"
_NOT_HANDLED_LAB = "lab rows already cleared / reachable by namespace"

#: Every other ``CONTENT_COLUMNS`` entry, with the reason this clear leaves it alone. A content
#: column named in neither this mapping nor ``HANDLED_TABLES`` is a test failure, so a newly
#: classified column cannot silently keep unmatched text forever.
NOT_HANDLED: dict[tuple[str, str], str] = {
    ("merge_audit", "snapshot_json"): _NOT_HANDLED_UNDO,
    ("mcp_events", "payload_preview"): _NOT_HANDLED_KEYED,
    ("mcp_events", "error"): _NOT_HANDLED_KEYED,
    ("recall_query_log", "query"): _NOT_HANDLED_KEYED,
    ("recall_receipts", "reason"): _NOT_HANDLED_KEYED,
    ("graphiti_observations", "payload"): _NOT_HANDLED_KEYED,
    ("graphiti_replay_vectors", "vector"): _NOT_HANDLED_KEYED,
    ("recall_lab_runs", "query"): _NOT_HANDLED_LAB,
    ("recall_lab_runs", "arms_json"): _NOT_HANDLED_LAB,
    ("recall_lab_runs", "request_json"): _NOT_HANDLED_LAB,
    ("recall_lab_runs", "result_json"): _NOT_HANDLED_LAB,
    ("extraction_lab_runs", "current_message"): _NOT_HANDLED_LAB,
    ("extraction_lab_runs", "arms_json"): _NOT_HANDLED_LAB,
    ("extraction_lab_runs", "request_json"): _NOT_HANDLED_LAB,
    ("extraction_lab_runs", "result_json"): _NOT_HANDLED_LAB,
}


def handled_columns() -> frozenset[tuple[str, str]]:
    """Every ``(table, column)`` pair this clear may blank."""
    return frozenset(
        (spec.table, column) for spec in HANDLED_TABLES for column in spec.content_columns
    )


# --------------------------------------------------------------------------- schema

#: The one row recording the boundaries this one-time clear runs inside.
STATE_TABLE = "unmatched_history_clear"
#: Every graph store a normal start has used with this sidecar while the clear was not done.
STORES_TABLE = "unmatched_history_clear_stores"

# The table name is written out here so a reader of the DDL sees the table it creates; the
# statements below keep using ``STATE_TABLE``.
_STATE_DDL = """
CREATE TABLE IF NOT EXISTS unmatched_history_clear (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    started_at     TEXT NOT NULL,
    cutoff         TEXT NOT NULL,
    done_at        TEXT
)
"""
_STORES_DDL = """
CREATE TABLE IF NOT EXISTS unmatched_history_clear_stores (
    store_identity TEXT PRIMARY KEY,
    first_seen_at  TEXT NOT NULL
)
"""

# The erasure lookup inside the write transaction filters on ``subject_value`` alone, and the
# existing index starts with ``subject_type``, so it cannot serve that lookup.
_ERASURE_SUBJECTS_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_erasure_subjects_subject_value "
    "ON erasure_subjects (subject_value)"
)

_STATE_DONE_AT_SQL = f"SELECT done_at FROM {STATE_TABLE} WHERE id = 1"
_INSERT_STATE_SQL = (
    f"INSERT OR IGNORE INTO {STATE_TABLE} (id, started_at, cutoff) VALUES (1, ?, ?)"
)
_SELECT_STATE_SQL = (
    f"SELECT started_at, cutoff, done_at FROM {STATE_TABLE} WHERE id = 1"
)
_MARK_DONE_SQL = f"UPDATE {STATE_TABLE} SET done_at = ? WHERE id = 1"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create both state tables and the erasure-subjects value index. Runs DDL; never commits."""
    conn.execute(_STATE_DDL)
    conn.execute(_STORES_DDL)
    conn.execute(_ERASURE_SUBJECTS_INDEX_DDL)


@dataclass(frozen=True)
class ClearState:
    """The one state row: when the clear was claimed, its cutoff and when it finished."""

    started_at: str
    cutoff: str
    done_at: str | None


def has_table(conn: sqlite3.Connection, table: str) -> bool:
    """Whether ``table`` exists in this database."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1", (table,)
    ).fetchone()
    return row is not None


def fetch_done_at(conn: sqlite3.Connection) -> str | None:
    """The recorded ``done_at``, or None when the state table or its row is absent."""
    if not has_table(conn, STATE_TABLE):
        return None
    row = conn.execute(_STATE_DONE_AT_SQL).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def insert_state(conn: sqlite3.Connection, *, started_at: str, cutoff: str) -> None:
    """Claim the boundaries of the clear if no process has yet; never commits."""
    conn.execute(_INSERT_STATE_SQL, (started_at, cutoff))


def record_store(conn: sqlite3.Connection, store_identity: str, seen_at: str) -> None:
    """Record that a start used this graph store with this sidecar; never commits.

    Creates only its own table, so it can run before any other store is ready.
    """
    conn.execute(_STORES_DDL)
    conn.execute(
        f"INSERT OR IGNORE INTO {STORES_TABLE} (store_identity, first_seen_at) VALUES (?, ?)",
        (store_identity, seen_at),
    )


def only_store_seen(conn: sqlite3.Connection, store_identity: str) -> bool:
    """Whether ``store_identity`` is the one graph store ever recorded for this sidecar."""
    rows = conn.execute(f"SELECT store_identity FROM {STORES_TABLE} LIMIT 2").fetchall()
    return [row[0] for row in rows] == [store_identity]


def fetch_state(conn: sqlite3.Connection) -> ClearState | None:
    """The stored state row, or None when there is none."""
    row = conn.execute(_SELECT_STATE_SQL).fetchone()
    if row is None:
        return None
    return ClearState(
        started_at=str(row[0]),
        cutoff=str(row[1]),
        done_at=None if row[2] is None else str(row[2]),
    )


def mark_done(conn: sqlite3.Connection, done_at: str) -> None:
    """Stamp ``done_at`` on the one state row; never commits."""
    conn.execute(_MARK_DONE_SQL, (done_at,))


# --------------------------------------------------------------------------- paging


@dataclass(frozen=True)
class PageRow:
    """One source row read for a decision: its rowid and its declared column values."""

    rowid: int
    values: Mapping[str, object]


def page_columns(spec: HandledTable) -> tuple[str, ...]:
    """The columns a page of ``spec`` reads, in a fixed order, each named once."""
    columns: list[str] = []
    for column in (
        *spec.decision_columns,
        *spec.key_columns,
        *spec.time_columns,
        *spec.content_columns,
    ):
        if column not in columns:
            columns.append(column)
    return tuple(columns)


def fetch_page(
    conn: sqlite3.Connection, spec: HandledTable, after_rowid: int, batch_size: int
) -> list[PageRow]:
    """One keyset page of rows where at least one handled column is non-blank.

    Paged by ``rowid`` so no OFFSET is needed and a row blanked mid-scan cannot shift the
    window. Read fully, with the cursor closed, under :func:`lenient_text`, so an undecodable
    value is a value rather than a failed read.
    """
    columns = page_columns(spec)
    populated = " OR ".join(
        f"({column} IS NOT NULL AND {column} != '' AND {column} != ?)"
        for column in spec.content_columns
    )
    # Table and column names are declarations from this module, never caller input; the values
    # (the tag marker, the keyset cursor and the limit) are all bound.
    sql = (
        f"SELECT rowid, {', '.join(columns)} FROM {spec.table} "
        f"WHERE rowid > ? AND ({populated}) ORDER BY rowid LIMIT ?"
    )
    params = (after_rowid, *(ERASED_MARKER for _ in spec.content_columns), batch_size)
    with lenient_text(conn):
        cursor = conn.execute(sql, params)
        try:
            rows = cursor.fetchall()
        finally:
            cursor.close()
    return [PageRow(int(row[0]), dict(zip(columns, row[1:]))) for row in rows]


def chunks(values: Sequence[str], size: int = CHUNK_SIZE) -> Iterator[tuple[str, ...]]:
    """Split ``values`` into tuples of at most ``size``, so no IN list outgrows SQLite."""
    ordered = list(values)
    for start in range(0, len(ordered), size):
        yield tuple(ordered[start : start + size])


def _rows(
    conn: sqlite3.Connection, sql: str, params: Sequence[object]
) -> list[tuple[object, ...]]:
    """Fetch one whole statement's rows and close its cursor before returning."""
    with lenient_text(conn):
        cursor = conn.execute(sql, list(params))
        try:
            return cursor.fetchall()
        finally:
            cursor.close()


def fetch_operation_subjects(
    conn: sqlite3.Connection, op_ids: Sequence[str]
) -> dict[str, tuple[object, ...]]:
    """``op_id -> subject uuids`` as stored; an op with no subject row is absent."""
    found: dict[str, list[object]] = {}
    for chunk in chunks(sorted(set(op_ids))):
        slots = ",".join("?" for _ in chunk)
        rows = _rows(
            conn,
            "SELECT op_id, subject_uuid FROM graph_operation_subjects "
            f"WHERE op_id IN ({slots})",
            chunk,
        )
        for row in rows:
            found.setdefault(str(row[0]), []).append(row[1])
    return {op_id: tuple(values) for op_id, values in found.items()}


# --------------------------------------------------------------------------- SQLite sources

_DEPARTED_LOOKUP_SQL = (
    "SELECT DISTINCT subject_uuid FROM departed_subjects WHERE subject_uuid IN ({slots})"
)
_ERASURE_LOOKUP_SQL = (
    "SELECT DISTINCT subject_value FROM erasure_subjects WHERE subject_value IN ({slots})"
)
_PENDING_JOURNAL_LOOKUP_SQL = (
    "SELECT DISTINCT s.subject_uuid FROM graph_operation_subjects s "
    "JOIN graph_operations g ON g.op_id = s.op_id "
    f"WHERE s.subject_uuid IN ({{slots}}) AND g.state NOT IN "
    f"({_sql_literals(TERMINAL_OPERATION_STATES)})"
)
# An undo can bring back an item whose snapshot is still stored. Any state counts: an undo that
# finishes after the graph answer leaves its forward row REVERSED with the item live again. The
# last placeholder of both lookups is the erasure marker.
_UNDO_AUDIT_LOOKUP_SQL = (
    "SELECT DISTINCT absorbed_uuid FROM merge_audit WHERE absorbed_uuid IN ({slots}) "
    "AND snapshot_json IS NOT NULL AND snapshot_json != '' AND snapshot_json != ?"
)
_UNDO_JOURNAL_LOOKUP_SQL = (
    "SELECT DISTINCT s.subject_uuid FROM graph_operation_subjects s "
    "JOIN graph_operations g ON g.op_id = s.op_id "
    "WHERE s.subject_uuid IN ({slots}) "
    f"AND g.operation_kind NOT IN ({_sql_literals(DELETE_OPERATION_KINDS)}) "
    "AND g.before_snapshot_json IS NOT NULL AND g.before_snapshot_json != '' "
    "AND g.before_snapshot_json != ?"
)


def _lookup_values(
    conn: sqlite3.Connection,
    template: str,
    values: Sequence[str],
    trailing: tuple[str, ...] = (),
) -> set[str]:
    """The stored values of ``values`` found by ``template``; undecodable text matches nothing."""
    found: set[str] = set()
    for chunk in chunks(values):
        slots = ",".join("?" for _ in chunk)
        for row in _rows(conn, template.format(slots=slots), (*chunk, *trailing)):
            if row and isinstance(row[0], str):
                found.add(row[0])
    return found


def sqlite_matches(
    conn: sqlite3.Connection, forms: Mapping[str, frozenset[str]]
) -> set[str]:
    """Candidates a SQLite source still accounts for, so their rows are kept.

    ``forms`` maps each candidate's stripped uuid to every spelling it was stored as, and a
    value found under any spelling matches that candidate. The three sources are the departed
    record, the erasure inventory and the subjects of a journal row that has not reached a
    terminal state. Called inside the caller's write transaction: an item that left the graph
    after the graph answer has a ``departed_subjects`` row by then.
    """
    values = sorted({form for group in forms.values() for form in group})
    found = _lookup_values(conn, _DEPARTED_LOOKUP_SQL, values)
    found |= _lookup_values(conn, _ERASURE_LOOKUP_SQL, values)
    found |= _lookup_values(conn, _PENDING_JOURNAL_LOOKUP_SQL, values)
    return {candidate for candidate, group in forms.items() if group & found}


def undoable_matches(
    conn: sqlite3.Connection, forms: Mapping[str, frozenset[str]]
) -> set[str]:
    """Candidates that undo data still stored could bring back to the graph.

    Kept apart from ``sqlite_matches``: the erase reply asks that one about the undo rows
    themselves, and here every such row would match itself.
    """
    values = sorted({form for group in forms.values() for form in group})
    found = _lookup_values(conn, _UNDO_AUDIT_LOOKUP_SQL, values, (ERASED_MARKER,))
    found |= _lookup_values(conn, _UNDO_JOURNAL_LOOKUP_SQL, values, (ERASED_MARKER,))
    return {candidate for candidate, group in forms.items() if group & found}


# --------------------------------------------------------------------------- guarded writes


def column_is_not_null(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Whether ``column`` is declared NOT NULL, so blanking it must write the erasure marker.

    ``erasure_purge`` asks the same question with its own private probe; a NOT NULL column
    cannot hold NULL, and ``''`` would be indistinguishable from a corrupt row.
    """
    for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if row[1] == column:
            return bool(row[3])
    return False


def blank_column(
    conn: sqlite3.Connection, spec: HandledTable, row: PageRow, column: str
) -> int:
    """Blank one content column of one row, guarded by everything the decision rested on.

    Every key, guard and time column is re-compared with ``IS ?`` against the value that was
    read, so a row rewritten since is left alone; the column itself must still hold text that
    is not the erasure marker. Returns the number of rows changed (0 or 1). Identifiers are
    this module's declarations; every value is bound.
    """
    clauses = ["rowid = ?"]
    params: list[object] = [row.rowid]
    for name in (*spec.key_columns, *spec.guard_columns, *spec.time_columns):
        clauses.append(f"{name} IS ?")
        params.append(row.values.get(name))
    clauses.extend(spec.update_predicates)
    clauses.append(f"{column} IS NOT NULL AND {column} != '' AND {column} != ?")
    params.append(ERASED_MARKER)
    blank: object = ERASED_MARKER if column_is_not_null(conn, spec.table, column) else None
    cursor = conn.execute(
        f"UPDATE {spec.table} SET {column} = ? WHERE " + " AND ".join(clauses),
        [blank, *params],
    )
    return int(cursor.rowcount)
