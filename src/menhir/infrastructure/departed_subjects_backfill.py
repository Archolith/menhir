"""Backfill ``departed_subjects`` from the history rows that still name their owners.

``departed_subjects`` records ``uuid -> namespace`` before a node leaves the graph, so a later
namespace erase can find the history rows about it. Nodes deleted or merged by an older build
left their journals and merge audits behind without that record. This module reads those older
SQLite rows and records what they provably say about each node's silo.

The reader is pure: SELECTs only, keyset-paged, with every page fully fetched and its cursor
closed before the page is decoded or yielded. The writer commits one short transaction per page
so the write lock is never held while scanning or decoding, and calls the optional batch hook
between pages so a test can interleave another writer. The journal opener reuses the reader
once, guarded by a marker table, to record departures from rows left by an older build.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain import merge_snapshot as ms
from menhir.domain.erasure import is_erased_marker
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    Departure,
    departures_from_node,
    ensure_schema,
    fence_key_from_properties,
    record_departures,
)
from menhir.infrastructure.graph_operations_graph_step import lenient_text
from menhir.infrastructure.graph_operations_model import encodes_utf8
from menhir.infrastructure.telemetry import connect_telemetry_db

logger = logging.getLogger(__name__)

#: Rows read per keyset page.
BATCH_SIZE = 500

#: Journal operation kinds that carry a plain delete snapshot.
ENTITY_DELETE = "ENTITY_DELETE"
SESSION_TTL_DELETE = "SESSION_TTL_DELETE"
DECAY_DELETE = "DECAY_DELETE"
#: Journal operation kind whose snapshot carries both a survivor and an absorbed node.
ENTITY_MERGE = "ENTITY_MERGE"
#: Split kinds whose evidence is the request only (the undo row's snapshot is NULL).
ENTITY_SPLIT = "ENTITY_SPLIT"
ENTITY_SPLIT_UNDO = "ENTITY_SPLIT_UNDO"

_DELETE_KINDS = frozenset({ENTITY_DELETE, SESSION_TTL_DELETE, DECAY_DELETE})
_SPLIT_KINDS = frozenset({ENTITY_SPLIT, ENTITY_SPLIT_UNDO})

_NO_KEY = object()

#: Errors a malformed decoded value may raise. SQLite errors are deliberately NOT caught here.
_DECODE_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
    IndexError,
    OverflowError,
    RecursionError,
)


def read_departure_batches(
    conn: sqlite3.Connection, *, batch_size: int = BATCH_SIZE
) -> Iterator[list[Departure]]:
    """Yield one list of departures per source page; missing source tables are empty.

    Every page is read with ``fetchall`` inside :func:`lenient_text` and its cursor is closed
    before the page is decoded or yielded. Keyset paging by primary key has no OFFSET, so the
    scan continues correctly past an undecodable ``op_id`` (and a real BLOB key).
    """
    if _has_table(conn, "graph_operations"):
        yield from _graph_operations_batches(conn, batch_size)
    if _has_table(conn, "merge_audit"):
        yield from _merge_audit_batches(conn, batch_size)


def backfill_departures(
    db_path: Path,
    *,
    batch_size: int = BATCH_SIZE,
    batch_hook: Callable[[], None] | None = None,
) -> int:
    """Record departures from every older journal and merge-audit row; return rows inserted.

    Each batch is inserted and committed in one short transaction, then ``batch_hook`` (if
    given) runs after the commit with no cursor or write lock held. The full rescan is
    idempotent: ``INSERT OR IGNORE`` makes a second run insert nothing.
    """
    conn = connect_telemetry_db(Path(db_path))
    try:
        ensure_schema(conn)
        conn.commit()
        inserted = 0
        for batch in read_departure_batches(conn, batch_size=batch_size):
            inserted += record_departures(batch, conn=conn)
            conn.commit()
            if batch_hook is not None:
                batch_hook()
        return inserted
    finally:
        conn.close()


def read_all_departures(db_path: Path) -> Iterator[list[Departure]]:
    """Dry-run form of the backfill: read the pages without creating or writing anything."""
    path = Path(db_path)
    if not path.exists():
        return
    conn = sqlite3.connect(path)
    try:
        yield from read_departure_batches(conn)
    finally:
        conn.close()


def backfill_departures_once(conn: sqlite3.Connection) -> None:
    """Run the backfill once, guarded by ``departed_subjects_backfill``.

    Call it with no open transaction. Each page commits on its own, so another process waits
    for one page's inserts, never for the scan. The marker commits last: a run that fails or is
    killed part way keeps the pages it finished and is repeated in full at the next journal
    readiness. A ``sqlite3.Error`` logs only the error type name and returns.
    """
    try:
        if conn.execute("SELECT 1 FROM departed_subjects_backfill LIMIT 1").fetchone():
            return
        for batch in read_departure_batches(conn):
            record_departures(batch, conn=conn)
            conn.commit()
        conn.execute(
            "INSERT INTO departed_subjects_backfill (done_at) VALUES (?)",
            (_utc_now_iso(),),
        )
        conn.commit()
    except sqlite3.Error as exc:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        logger.warning("departed_subjects backfill skipped: %s", type(exc).__name__)


# --------------------------------------------------------------------------- paging

def _fetch_rows(
    conn: sqlite3.Connection, sql: str, params: tuple[object, ...]
) -> list[tuple[object, ...]]:
    """Fetch one whole page and close its cursor before returning."""
    with lenient_text(conn):
        cursor = conn.execute(sql, params)
        try:
            return cursor.fetchall()
        finally:
            cursor.close()


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    rows = _fetch_rows(
        conn,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    return bool(rows)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = _fetch_rows(conn, f"PRAGMA table_info({table})", ())
    return any(len(row) > 1 and row[1] == column for row in rows)


_GRAPH_OPERATIONS_SELECT = (
    "SELECT op_id, operation_kind, request_json, before_snapshot_json "
    "FROM graph_operations "
)
_GRAPH_OPERATIONS_AFTER = _GRAPH_OPERATIONS_SELECT + "WHERE op_id > ? ORDER BY op_id LIMIT ?"
_GRAPH_OPERATIONS_AFTER_TEXT = (
    _GRAPH_OPERATIONS_SELECT + "WHERE op_id > CAST(? AS TEXT) ORDER BY op_id LIMIT ?"
)


def _graph_operations_page(
    conn: sqlite3.Connection, last_key: object, batch_size: int
) -> list[tuple[object, ...]]:
    if last_key is _NO_KEY:
        return _fetch_rows(
            conn, _GRAPH_OPERATIONS_SELECT + "ORDER BY op_id LIMIT ?", (batch_size,)
        )
    # The lenient reader's undecodable TEXT is a bytes subclass; a real BLOB is exactly bytes.
    # Cast only the former so TEXT ordering continues; a BLOB key binds unchanged.
    if isinstance(last_key, bytes) and type(last_key) is not bytes:
        return _fetch_rows(
            conn, _GRAPH_OPERATIONS_AFTER_TEXT, (bytes(last_key), batch_size)
        )
    return _fetch_rows(conn, _GRAPH_OPERATIONS_AFTER, (last_key, batch_size))


def _graph_operations_batches(
    conn: sqlite3.Connection, batch_size: int
) -> Iterator[list[Departure]]:
    last_key: object = _NO_KEY
    while True:
        rows = _graph_operations_page(conn, last_key, batch_size)
        if not rows:
            return
        yield _decode_graph_operations_rows(rows)
        if len(rows) < batch_size:
            return
        last_key = rows[-1][0]


def _merge_audit_page(
    conn: sqlite3.Connection,
    last_key: object,
    batch_size: int,
    *,
    has_namespace: bool,
) -> list[tuple[object, ...]]:
    columns = "id, absorbed_uuid, snapshot_json"
    if has_namespace:
        columns += ", absorbed_namespace"
    sql = f"SELECT {columns} FROM merge_audit "
    if last_key is _NO_KEY:
        return _fetch_rows(conn, sql + "ORDER BY id LIMIT ?", (batch_size,))
    return _fetch_rows(conn, sql + "WHERE id > ? ORDER BY id LIMIT ?", (last_key, batch_size))


def _merge_audit_batches(
    conn: sqlite3.Connection, batch_size: int
) -> Iterator[list[Departure]]:
    has_namespace = _has_column(conn, "merge_audit", "absorbed_namespace")
    last_key: object = _NO_KEY
    while True:
        rows = _merge_audit_page(conn, last_key, batch_size, has_namespace=has_namespace)
        if not rows:
            return
        yield _decode_merge_audit_rows(rows)
        if len(rows) < batch_size:
            return
        last_key = rows[-1][0]


# --------------------------------------------------------------------------- decoding


def _is_storable_departure(departure: Departure) -> bool:
    """A departure whose uuid and namespace SQLite can store as UTF-8 TEXT."""
    if not isinstance(departure.subject_uuid, str) or not isinstance(departure.namespace, str):
        return False
    return bool(
        departure.subject_uuid.strip()
        and encodes_utf8(departure.subject_uuid)
        and encodes_utf8(departure.namespace)
    )


def _has_namespace_evidence(properties: Mapping[str, object]) -> bool:
    """True only when ``namespace`` or ``group_id`` is present with a non-None value."""
    return any(properties.get(key) is not None for key in ("namespace", "group_id"))


def _load_json_object(raw: object) -> dict[str, object] | None:
    """Parse a plain or flat audit JSON object; tombstones and non-text return None."""
    if not isinstance(raw, str):
        return None
    if is_erased_marker(raw):
        return None
    try:
        value = ms.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _decode_graph_operations_rows(rows: list[tuple[object, ...]]) -> list[Departure]:
    departures: list[Departure] = []
    for row in rows:
        try:
            departures.extend(
                _departures_from_graph_operation(row[1], row[2], row[3])
            )
        except _DECODE_ERRORS:
            continue
    return departures


def _departures_from_graph_operation(
    kind: object, request_json: object, snapshot_json: object
) -> list[Departure]:
    if kind in _DELETE_KINDS:
        return _departures_from_delete_snapshot(snapshot_json)
    if kind == ENTITY_MERGE:
        return _departures_from_merge_snapshot(snapshot_json)
    if kind in _SPLIT_KINDS:
        return _departures_from_split_request(request_json)
    return []


def _departures_from_delete_snapshot(snapshot_json: object) -> list[Departure]:
    snapshot = _load_json_object(snapshot_json)
    if snapshot is None:
        return []
    nodes = snapshot.get("nodes")
    if not isinstance(nodes, dict):
        return []
    departures: list[Departure] = []
    for node in nodes.values():
        departures.extend(_departures_from_encoded_node(node))
    return departures


def _departures_from_merge_snapshot(snapshot_json: object) -> list[Departure]:
    raw = _load_json_object(snapshot_json)
    if raw is None:
        return []
    try:
        body = ms.load_snapshot(raw)
    except _DECODE_ERRORS:
        return []
    if not isinstance(body, dict):
        return []
    departures: list[Departure] = []
    for key in ("survivor", "absorbed"):
        departures.extend(_departures_from_encoded_node(body.get(key)))
    return departures


def _departures_from_encoded_node(node: object) -> list[Departure]:
    """Departures for one encoded snapshot node; a bad node records nothing rather than raise."""
    if not isinstance(node, dict):
        return []
    try:
        decoded = ms.decode_node(dict(node))
        uuid = decoded["uuid"]
        labels = decoded["labels"]
        properties = decoded["properties"]
        if not isinstance(properties, dict) or not _has_namespace_evidence(properties):
            return []
        if not isinstance(uuid, str) or not uuid.strip():
            return []
        departures = departures_from_node(uuid, labels, properties)
    except _DECODE_ERRORS:
        return []
    return [item for item in departures if _is_storable_departure(item)]


def _departures_from_split_request(request_json: object) -> list[Departure]:
    request = _load_json_object(request_json)
    if request is None:
        return []
    namespace = request.get("namespace")
    if not isinstance(namespace, str) or not namespace.strip() or not encodes_utf8(namespace):
        return []
    key = normalize_namespace(namespace)
    departures: list[Departure] = []
    for field in ("original_uuid", "new_uuid"):
        subject_uuid = request.get(field)
        if (
            not isinstance(subject_uuid, str)
            or not subject_uuid.strip()
            or not encodes_utf8(subject_uuid)
        ):
            continue
        departure = Departure(subject_uuid, key, KIND_NODE)
        if _is_storable_departure(departure):
            departures.append(departure)
    return departures


def _decode_merge_audit_rows(rows: list[tuple[object, ...]]) -> list[Departure]:
    departures: list[Departure] = []
    for row in rows:
        column = row[3] if len(row) > 3 else None
        try:
            departures.extend(_departures_from_merge_audit_row(row[1], row[2], column))
        except _DECODE_ERRORS:
            continue
    return departures


def _decode_tagged_properties(raw: Mapping[str, object]) -> dict[str, object]:
    """Decode merge_snapshot-tagged values; a malformed tagged value raises to skip the row."""
    return {str(key): ms.decode_value(value) for key, value in raw.items()}


def _column_namespace(raw: object) -> str | None:
    """The trimmed nonblank absorbed_namespace column, or None. A damaged value raises."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("absorbed_namespace is not text")
    stripped = raw.strip()
    return stripped or None


def _departures_from_merge_audit_row(
    absorbed_uuid: object, snapshot_json: object, absorbed_namespace: object
) -> list[Departure]:
    if (
        not isinstance(absorbed_uuid, str)
        or not absorbed_uuid.strip()
        or not encodes_utf8(absorbed_uuid)
    ):
        return []
    entry = _load_json_object(snapshot_json)
    if entry is None:
        return []
    properties_raw = entry.get("properties")
    if properties_raw is None:
        properties_raw = {}
    if not isinstance(properties_raw, Mapping):
        return []
    properties = _decode_tagged_properties(properties_raw)
    column = _column_namespace(absorbed_namespace)
    if _has_namespace_evidence(properties):
        return _departures_from_merge_snapshot_props(
            absorbed_uuid, entry, properties, column
        )
    return _departures_from_merge_column(absorbed_uuid, column)


def _departures_from_merge_snapshot_props(
    absorbed_uuid: str,
    entry: Mapping[str, object],
    properties: Mapping[str, object],
    column: str | None,
) -> list[Departure]:
    if column is not None and normalize_namespace(column) != fence_key_from_properties(properties):
        return []
    labels = entry.get("labels")
    label_list = labels if isinstance(labels, (list, tuple)) else ()
    departures = departures_from_node(absorbed_uuid, label_list, properties)
    return [item for item in departures if _is_storable_departure(item)]


def _departures_from_merge_column(absorbed_uuid: str, column: str | None) -> list[Departure]:
    if column is None or not encodes_utf8(column):
        return []
    key = normalize_namespace(column)
    if key == DEFAULT_NAMESPACE:
        return []
    departure = Departure(absorbed_uuid, key, KIND_NODE)
    return [departure] if _is_storable_departure(departure) else []
