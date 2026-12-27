"""Read-only check for undo-merge history that no namespace can tie to a silo.

A namespace erase can only remove sidecar rows it can attribute to the erased namespace.
A merge audit row or a terminal ``ENTITY_MERGE`` journal row is reported here only when its
snapshot still survives, its namespace lineage is absent, and none of its participants is
live, departed, erasure-recorded or the subject of a pending journal operation: no later
namespace erase can find it. A row with any participant matched by one of those sources is
not reported. This module reports whether any reported row exists so the erase reply can say
that the undo-merge history is kept.

The query is read-only: it opens the sidecar in ro mode, creates no tables or files, never
asks for the store identity, and keeps no SQLite transaction open across a graph call.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid as uuidlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure import unmatched_history as uh
from menhir.infrastructure.departed_subjects_backfill import ENTITY_MERGE
from menhir.infrastructure.graph_operations_graph_step import lenient_text
from menhir.infrastructure.telemetry import default_telemetry_db_path

__all__ = [
    "MAX_ROWS",
    "PAGE_SIZE",
    "KEPT_TEXT",
    "UNCHECKED_TEXT",
    "unattributed_undo_notes",
]

#: Exact reply text when an unattributable undo-merge row is kept.
KEPT_TEXT = "undo-merge history that no longer names its namespace"
#: Exact reply text when the bounded read could not establish the answer.
UNCHECKED_TEXT = "undo-merge history could not be checked"

#: Largest number of candidate rows the bounded read examines before reporting unchecked.
MAX_ROWS = 20000
#: Rows read per keyset page from each source table.
PAGE_SIZE = 200
_STATE_SLOTS = ", ".join("?" for _ in uh.TERMINAL_OPERATION_STATES)
_TERMINAL_LIST = ", ".join(f"'{state}'" for state in uh.TERMINAL_OPERATION_STATES)
_MERGE_PAGE_SQL = (
    "SELECT rowid, survivor_uuid, absorbed_uuid FROM merge_audit "
    "WHERE rowid > ? AND snapshot_json IS NOT NULL AND snapshot_json != '' "
    "AND snapshot_json != ? AND survivor_namespace IS NULL AND absorbed_namespace IS NULL "
    "ORDER BY rowid LIMIT ?"
)
_OPERATION_PAGE_SQL = (
    "SELECT rowid, op_id, target_uuid FROM graph_operations "
    f"WHERE rowid > ? AND operation_kind = ? AND state IN ({_STATE_SLOTS}) "
    "AND before_snapshot_json IS NOT NULL AND before_snapshot_json != '' "
    "AND before_snapshot_json != ? ORDER BY rowid LIMIT ?"
)

_DEPARTED_SQL = (
    "SELECT DISTINCT subject_uuid FROM departed_subjects WHERE subject_uuid IN ({slots})"
)
_ERASURE_SQL = (
    "SELECT DISTINCT subject_value FROM erasure_subjects WHERE subject_value IN ({slots})"
)
_PENDING_JOURNAL_SQL = (
    "SELECT DISTINCT s.subject_uuid FROM graph_operation_subjects s "
    "JOIN graph_operations g ON g.op_id = s.op_id "
    f"WHERE s.subject_uuid IN ({{slots}}) AND g.state NOT IN ({_TERMINAL_LIST})"
)

logger = logging.getLogger(__name__)


class UnattributedGraphQueries(Protocol):
    """The three graph reads the check makes, and nothing else."""

    def live_node_uuids(self, uuids: list[str]) -> set[str]: ...

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]: ...

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]: ...


@dataclass(frozen=True)
class _Candidate:
    """One eligible sidecar row: its rowid and every uuid key it names."""

    rowid: int
    participants: tuple[object, ...]


class _BoundHit(Exception):
    """The bounded scan reached its row ceiling without finishing."""


def unattributed_undo_notes(
    graph_adapter: UnattributedGraphQueries,
    db_path: Path | None = None,
    *,
    page_size: int | None = None,
    max_rows: int | None = None,
) -> tuple[str, ...]:
    """The reply note for undo-merge history that no namespace can reach.

    Returns an empty tuple when no such row exists, ``(KEPT_TEXT,)`` when one is found,
    or ``(UNCHECKED_TEXT,)`` when the bounded read fails or exhausts its row ceiling.
    Never raises into the caller's reply.
    """
    try:
        path = Path(db_path) if db_path is not None else Path(default_telemetry_db_path())
        page = PAGE_SIZE if page_size is None else page_size
        limit = MAX_ROWS if max_rows is None else max_rows
        if not path.is_file():
            return ()
        conn = _connect_readonly(path)
        try:
            found = _find_unattributed(
                graph_adapter, conn, page_size=page, max_rows=limit
            )
        finally:
            conn.close()
    except _BoundHit:
        logger.warning("unattributed undo check stopped at its row bound")
        return (UNCHECKED_TEXT,)
    except Exception as exc:  # a failed check reports, it never raises into the reply
        logger.warning("unattributed undo check failed: %s", type(exc).__name__)
        return (UNCHECKED_TEXT,)
    return (KEPT_TEXT,) if found else ()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """Open the sidecar read-only, creating no file, WAL or transaction."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, isolation_level=None)


# --------------------------------------------------------------------------- scan


def _find_unattributed(
    graph_adapter: UnattributedGraphQueries,
    conn: sqlite3.Connection,
    *,
    page_size: int,
    max_rows: int,
) -> bool:
    """Page both candidate tables by rowid and stop at the first page with a counted row.

    Once the row budget is spent, one more candidate is probed for rather than assumed, so a
    table holding exactly ``max_rows`` candidates is scanned to its end, not refused.
    """
    examined = 0
    for table in ("merge_audit", "graph_operations"):
        if not uh.has_table(conn, table):
            continue
        after = 0
        while True:
            budget = max_rows - examined
            limit = min(page_size, budget) if budget > 0 else 1
            candidates = _candidate_page(conn, table, after, limit)
            if not candidates:
                break
            if budget <= 0:
                raise _BoundHit
            if _page_has_counted(graph_adapter, conn, candidates):
                return True
            examined += len(candidates)
            if len(candidates) < limit:
                break
            after = candidates[-1].rowid
    return False


def _candidate_page(
    conn: sqlite3.Connection, table: str, after_rowid: int, limit: int
) -> list[_Candidate]:
    """One keyset page of rows with an unblanked snapshot and no namespace lineage."""
    if table == "merge_audit":
        rows = _query(conn, _MERGE_PAGE_SQL, (after_rowid, ERASED_MARKER, limit))
        return [_Candidate(int(row[0]), (row[1], row[2])) for row in rows]
    return _operation_candidates(conn, after_rowid, limit)


def _operation_candidates(
    conn: sqlite3.Connection, after_rowid: int, limit: int
) -> list[_Candidate]:
    """One page of terminal ENTITY_MERGE rows, with their indexed subjects read once."""
    rows = _query(
        conn,
        _OPERATION_PAGE_SQL,
        (
            after_rowid,
            ENTITY_MERGE,
            *uh.TERMINAL_OPERATION_STATES,
            ERASED_MARKER,
            limit,
        ),
    )
    op_ids = [row[1] for row in rows if isinstance(row[1], str)]
    subjects: Mapping[str, tuple[object, ...]] = {}
    if op_ids and uh.has_table(conn, "graph_operation_subjects"):
        subjects = uh.fetch_operation_subjects(conn, op_ids)
    candidates: list[_Candidate] = []
    for row in rows:
        op_id = row[1]
        values: tuple[object, ...] = ()
        if isinstance(op_id, str):
            values = subjects.get(op_id, ())
        candidates.append(_Candidate(int(row[0]), (*values, row[2])))
    return candidates


def _query(
    conn: sqlite3.Connection, sql: str, params: Sequence[object]
) -> list[tuple[object, ...]]:
    """Fetch one whole statement leniently and close its cursor before returning."""
    with lenient_text(conn):
        cursor = conn.execute(sql, list(params))
        try:
            return cursor.fetchall()
        finally:
            cursor.close()


def _page_has_counted(
    graph_adapter: UnattributedGraphQueries,
    conn: sqlite3.Connection,
    candidates: Sequence[_Candidate],
) -> bool:
    """Whether one page holds a row whose participants no source matches.

    Every candidate uuid of the page is asked of the graph and the SQLite sidecar in one batch;
    only the rows left unmatched by that first round ask the graph for the two relationship
    reads, and only about their own uuids. A row with no parseable uuid is counted at once.
    """
    rows = [_candidate_forms(candidate.participants) for candidate in candidates]
    if any(not forms for forms in rows):
        return True
    page_forms = _union_forms(rows)
    matched = _live_node_matches(graph_adapter, page_forms)
    matched |= _sqlite_matches(conn, page_forms)
    remaining = [forms for forms in rows if not set(forms) & matched]
    if not remaining:
        return False
    matched |= _relationship_matches(graph_adapter, _union_forms(remaining))
    return any(not set(forms) & matched for forms in remaining)


def _union_forms(
    spellings: Sequence[Mapping[str, frozenset[str]]],
) -> dict[str, frozenset[str]]:
    """One merged uuid -> spellings map over several rows, so each uuid is asked once."""
    merged: dict[str, set[str]] = {}
    for forms in spellings:
        for uuid, group in forms.items():
            merged.setdefault(uuid, set()).update(group)
    return {uuid: frozenset(group) for uuid, group in merged.items()}


def _candidate_forms(participants: Sequence[object]) -> dict[str, frozenset[str]]:
    """Each parseable participant mapped to its exact stored and trimmed spellings."""
    spellings: dict[str, set[str]] = {}
    for raw in participants:
        stripped = _uuid_text(raw)
        if stripped is None:
            continue
        spellings.setdefault(stripped, set()).update((str(raw), stripped))
    return {uuid: frozenset(group) for uuid, group in spellings.items()}


def _uuid_text(raw: object) -> str | None:
    """The trimmed text when ``raw`` parses as a uuid; anything else is not a key."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    try:
        uuidlib.UUID(text)
    except (ValueError, AttributeError, TypeError):
        return None
    return text


def _live_node_matches(
    graph_adapter: UnattributedGraphQueries, forms: Mapping[str, frozenset[str]]
) -> set[str]:
    """Candidate uuids the graph holds as live nodes, asked in chunks of the whole page."""
    found: set[str] = set()
    for chunk in uh.chunks(sorted(forms)):
        found |= _graph_answer(graph_adapter.live_node_uuids, list(chunk))
    return found


def _relationship_matches(
    graph_adapter: UnattributedGraphQueries, forms: Mapping[str, frozenset[str]]
) -> set[str]:
    """Remaining candidate uuids the graph holds as a live relationship or reserved episode."""
    found: set[str] = set()
    for chunk in uh.chunks(sorted(forms)):
        asked = list(chunk)
        found |= _graph_answer(graph_adapter.live_relationship_uuids, asked)
        found |= _graph_answer(graph_adapter.reserved_episode_uuids_among, asked)
    return found

def _graph_answer(
    ask: Callable[[list[str]], set[str]], chunk: list[str]
) -> set[str]:
    """One graph answer, which must be a set: None or another type is a failed read."""
    answer = ask(chunk)
    if not isinstance(answer, set):
        raise TypeError("a graph read did not return a set")
    return {str(value) for value in answer}


def _sqlite_matches(
    conn: sqlite3.Connection, forms: Mapping[str, frozenset[str]]
) -> set[str]:
    """Candidates a SQLite source still accounts for; a missing table means no rows."""
    sources = (
        "departed_subjects",
        "erasure_subjects",
        "graph_operation_subjects",
        "graph_operations",
    )
    if all(uh.has_table(conn, table) for table in sources):
        return uh.sqlite_matches(conn, forms)
    values = sorted({form for group in forms.values() for form in group})
    found: set[str] = set()
    if uh.has_table(conn, "departed_subjects"):
        found |= _lookup_values(conn, _DEPARTED_SQL, values)
    if uh.has_table(conn, "erasure_subjects"):
        found |= _lookup_values(conn, _ERASURE_SQL, values)
    if uh.has_table(conn, "graph_operation_subjects") and uh.has_table(
        conn, "graph_operations"
    ):
        found |= _lookup_values(conn, _PENDING_JOURNAL_SQL, values)
    return {candidate for candidate, group in forms.items() if group & found}


def _lookup_values(
    conn: sqlite3.Connection, template: str, values: Sequence[str]
) -> set[str]:
    """The stored values of ``values`` found by ``template``; missing tables read empty."""
    found: set[str] = set()
    for chunk in uh.chunks(values):
        slots = ",".join("?" for _ in chunk)
        for row in _query(conn, template.format(slots=slots), chunk):
            if row and isinstance(row[0], str):
                found.add(row[0])
    return found
