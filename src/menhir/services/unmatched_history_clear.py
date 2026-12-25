"""One-time clear of SQLite history text about items nothing accounts for any more (#895).

The sidecar keeps history text keyed by a graph uuid: field revisions, lifecycle notes, pending
actions, failure payloads, task events and the snapshots of closed journal rows. Once
an item has left the graph, only ``departed_subjects`` (or an erasure subject) still ties that
uuid to a namespace an erase could find. A row whose every item is gone from the graph AND
unknown to both records names nothing anyone can act on, and this module blanks its text once.

The clear is IRREVERSIBLE and runs unattended on every install, so it is built to keep a row
whenever the answer is not certain: a key that is not a uuid, a time that cannot be compared
with the cutoff, a graph answer that is not a set, a source table that is missing, an item that
departed while the graph was being asked. Any doubt keeps the row and, where a run cannot rely
on its own answer, the run stops without a done marker so the next start repeats it.

:func:`run_unmatched_history_clear` is started in the background by runtime startup and stopped
by shutdown through :func:`run_unmatched_history_clear_async`. The SQL and every declaration live
in :mod:`menhir.infrastructure.unmatched_history`; this module owns the order of operations, the
graph calls and the transaction boundaries.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
import time
import uuid as uuidlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Protocol

from menhir.clock import utc_now_iso
from menhir.infrastructure import unmatched_history as uh
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import McpTelemetryStore, connect_telemetry_db

__all__ = [
    "run_unmatched_history_clear",
    "run_unmatched_history_clear_async",
    "parse_instant",
]

logger = logging.getLogger(__name__)

#: The clear ran to its end; the state row carries its done marker.
DONE = "done"
#: A previous run finished: nothing is read from the graph at all.
ALREADY_DONE = "already_done"
#: The stop flag was set: the page in flight was rolled back and no marker was written.
STOPPED = "stopped"
#: A precondition is missing (graph age, store identity, backfill marker): nothing was touched.
NOT_DUE = "not_due"
#: Something failed: no done marker, the next start repeats the run.
FAILED = "failed"

#: How far before the run's start the cutoff is set: rows written since may still be in use.
CUTOFF_LAG = timedelta(hours=1)

#: Stands in for the graph's oldest item when only the sidecar is being asked.
_EPOCH = datetime.fromtimestamp(0, UTC)


class _Stopped(Exception):
    """Internal signal: the stop flag was set, so the page is rolled back and 'stopped' returned."""


class UnmatchedGraphQueries(Protocol):
    """The graph reads this clear makes, and nothing else."""

    def live_node_uuids(self, uuids: list[str]) -> set[str]: ...

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]: ...

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]: ...

    def oldest_item_created_at(self) -> str | None: ...

    def snapshot_store_identity(self) -> tuple[str, str | None] | None: ...


def run_unmatched_history_clear(
    graph_adapter: UnmatchedGraphQueries,
    db_path: Path,
    *,
    stop: threading.Event,
    batch_size: int = uh.CHUNK_SIZE,
) -> str:
    """Blank history text about items that are gone from the graph and recorded nowhere.

    Returns a short status: ``"done"`` (this run finished the clear), ``"already_done"`` (an
    earlier run did, and no graph read is made), ``"stopped"`` (the flag was set; nothing is
    marked done), ``"not_due"`` (a boundary could not be established; nothing was touched) or
    ``"failed"`` (an answer was missing or raised; the next start repeats the run).

    Never raises: a failure is logged by exception type name only, so no row text can reach the
    log. The connection is opened through the telemetry seam and always closed.
    """
    path = Path(db_path)
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_telemetry_db(path)
        status = _run(graph_adapter, conn, path, stop=stop, batch_size=batch_size)
    except _Stopped:
        _rollback(conn)
        status = STOPPED
    except Exception as exc:  # a failed run reports, it never raises
        _rollback(conn)
        logger.warning("unmatched history clear failed: %s", type(exc).__name__)
        status = FAILED
    finally:
        if conn is not None:
            conn.close()
    if status == DONE:
        _checkpoint_wal(path)
    return status


def _run(
    graph_adapter: UnmatchedGraphQueries,
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    stop: threading.Event,
    batch_size: int,
) -> str:
    """Claim the state row, then page every handled table, then mark the clear done."""
    if uh.fetch_done_at(conn) is not None:
        return ALREADY_DONE
    _ready_schemas(db_path)
    uh.ensure_schema(conn)
    conn.commit()
    _require_source_tables(conn)
    encoded_identity = _ready_identity(graph_adapter, conn)
    if encoded_identity is None:
        return NOT_DUE
    state = _claim_state(conn, encoded_identity)
    if state.done_at is not None:
        return ALREADY_DONE
    cutoff = parse_instant(state.cutoff)
    if cutoff is None:
        raise ValueError("stored cutoff is not an instant")
    if not _anything_to_decide(conn, cutoff=cutoff, stop=stop, batch_size=batch_size):
        # A new install: no row can ever become due, so the graph's age does not matter.
        uh.mark_done(conn, utc_now_iso())
        conn.commit()
        return DONE
    if state.store_identity != encoded_identity:
        logger.warning(
            "unmatched history clear not due: the graph store identity changed since the clear "
            "claimed its cutoff"
        )
        return NOT_DUE
    oldest = _oldest_before(graph_adapter, cutoff)
    if oldest is None:
        return NOT_DUE
    for spec in uh.HANDLED_TABLES:
        _clear_table(
            conn,
            graph_adapter,
            spec,
            cutoff=cutoff,
            oldest=oldest,
            identity=encoded_identity,
            stop=stop,
            batch_size=batch_size,
        )
    if stop.is_set():
        raise _Stopped
    uh.mark_done(conn, utc_now_iso())
    conn.commit()
    return DONE


def _ready_identity(
    graph_adapter: UnmatchedGraphQueries, conn: sqlite3.Connection
) -> str | None:
    """The encoded store identity once the backfill has finished, or None when not due."""
    if not _backfill_marker_present(conn):
        logger.warning(
            "unmatched history clear not due: the departed_subjects backfill has not finished"
        )
        return None
    identity = graph_adapter.snapshot_store_identity()
    if identity is None:
        logger.warning("unmatched history clear not due: the graph store identity is unknown")
        return None
    return json.dumps(identity)


def _anything_to_decide(
    conn: sqlite3.Connection, *, cutoff: datetime, stop: threading.Event, batch_size: int
) -> bool:
    """Whether any stored row could be cleared, judged from the sidecar alone."""
    for spec in uh.HANDLED_TABLES:
        after = 0
        while rows := uh.fetch_page(conn, spec, after, batch_size):
            if stop.is_set():
                raise _Stopped
            subjects = _page_subjects(conn, spec, rows)
            if any(
                _decide(spec, row, cutoff=cutoff, oldest=_EPOCH, subjects=subjects)
                for row in rows
            ):
                return True
            after = rows[-1].rowid
    return False


def _oldest_before(
    graph_adapter: UnmatchedGraphQueries, cutoff: datetime
) -> datetime | None:
    """The graph's oldest item, or None when the clear is not due.

    A row older than the graph's oldest item may simply be invisible to the graph, and a
    graph that is not older than the cutoff cannot speak for any row before it.
    """
    oldest = parse_instant(graph_adapter.oldest_item_created_at())
    if oldest is None:
        logger.warning("unmatched history clear not due: the graph's oldest item is unreadable")
        return None
    if oldest >= cutoff:
        logger.warning("unmatched history clear not due: the graph is younger than the cutoff")
        return None
    return oldest


def _ready_schemas(db_path: Path) -> None:
    """Ready every store whose tables the clear reads, so no source table is missing.

    ``GraphOperationsJournal._ensure_ready`` also runs the departed-subjects backfill, which is
    what writes the marker row this clear waits for. All four are SQLite-only: no graph call.
    """
    GraphOperationsJournal(db_path=db_path)._ensure_ready()  # noqa: SLF001 - no public ready
    McpTelemetryStore(db_path=db_path)._ensure_ready()  # noqa: SLF001 - no public ready
    PendingActionStore(db_path=db_path)._ensure_ready()  # noqa: SLF001 - no public ready
    ErasureSubjectStore(db_path=db_path).ensure_ready()


def _require_source_tables(conn: sqlite3.Connection) -> None:
    """Refuse to run with a source table missing: silence there would look like "nothing to clear"."""
    wanted = (*(spec.table for spec in uh.HANDLED_TABLES), *uh.LOOKUP_TABLES)
    missing = sorted({table for table in wanted if not uh.has_table(conn, table)})
    if missing:
        raise sqlite3.OperationalError("missing source tables: " + ", ".join(missing))


def _backfill_marker_present(conn: sqlite3.Connection) -> bool:
    """Whether the departed-subjects backfill finished: its marker row exists."""
    if not uh.has_table(conn, uh.BACKFILL_MARKER_TABLE):
        return False
    row = conn.execute(f"SELECT 1 FROM {uh.BACKFILL_MARKER_TABLE} LIMIT 1").fetchone()
    return row is not None


def _claim_state(conn: sqlite3.Connection, encoded_identity: str) -> uh.ClearState:
    """Insert the state row if this run is the first, commit, then read the stored one.

    Two processes can start at once: ``INSERT OR IGNORE`` on the fixed id lets the first writer
    win, and this always reads the stored row, so a retry reuses the cutoff and the identity the
    first run chose rather than moving them.
    """
    started_at = utc_now_iso()
    started = parse_instant(started_at)
    if started is None:
        raise ValueError("clock produced an unreadable timestamp")
    cutoff = (started - CUTOFF_LAG).isoformat()
    uh.insert_state(
        conn, started_at=started_at, cutoff=cutoff, store_identity=encoded_identity
    )
    conn.commit()
    state = uh.fetch_state(conn)
    if state is None:
        raise sqlite3.DatabaseError("the clear's state row is missing after its insert")
    return state


def parse_instant(raw: object) -> datetime | None:
    """A timezone-aware instant from an ISO-8601 value, or None when it cannot be compared.

    Accepts what Neo4j returns natively: a ``Z`` suffix, nanosecond fractions and a trailing
    bracketed zone such as ``+00:00[Etc/UTC]``, whose bracket part is dropped. A naive,
    missing, non-text (bytes) or unparseable value is None, and the caller keeps the row: an
    instant this cannot read is not evidence that a row is old enough to clear.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("]") and "[" in text:
        text = text[: text.index("[")].strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


# --------------------------------------------------------------------------- paging


def _clear_table(
    conn: sqlite3.Connection,
    graph_adapter: UnmatchedGraphQueries,
    spec: uh.HandledTable,
    *,
    cutoff: datetime,
    oldest: datetime,
    identity: str,
    stop: threading.Event,
    batch_size: int,
) -> None:
    """Page one handled table by rowid; each page is decided, asked and written on its own."""
    after = 0
    while True:
        if stop.is_set():
            raise _Stopped
        rows = uh.fetch_page(conn, spec, after, batch_size)
        if not rows:
            return
        _clear_page(
            conn,
            graph_adapter,
            spec,
            rows,
            cutoff=cutoff,
            oldest=oldest,
            identity=identity,
            stop=stop,
        )
        if len(rows) < batch_size:
            return
        after = rows[-1].rowid


def _clear_page(
    conn: sqlite3.Connection,
    graph_adapter: UnmatchedGraphQueries,
    spec: uh.HandledTable,
    rows: Sequence[uh.PageRow],
    *,
    cutoff: datetime,
    oldest: datetime,
    identity: str,
    stop: threading.Event,
) -> None:
    """Decide one page, ask the graph, then blank what is still unmatched in one transaction.

    The page is read, decoded and asked about with NO transaction open, so no other process is
    ever waiting on this one's write lock. Only the short blanking transaction takes the lock,
    and it re-reads the SQLite sources first: an item that left the graph between the graph
    answer and this UPDATE already has a departed record by then, and is kept.
    """
    subjects = _page_subjects(conn, spec, rows)
    decided: list[_Decision] = []
    for row in rows:
        decision = _decide(spec, row, cutoff=cutoff, oldest=oldest, subjects=subjects)
        if decision is not None:
            decided.append(decision)
    if not decided:
        return
    forms = _candidate_forms(decided)
    live = _graph_matches(graph_adapter, forms, stop=stop)
    # Asked after the answers: a store swapped under a running server must not be believed.
    if json.dumps(graph_adapter.snapshot_store_identity()) != identity:
        raise RuntimeError("the graph store changed during the clear")
    if stop.is_set():
        raise _Stopped
    conn.execute("BEGIN IMMEDIATE")
    try:
        unmatched = set(forms) - live - uh.sqlite_matches(conn, forms)
        _blank_rows(conn, decided, unmatched)
        conn.commit()
    except Exception:
        _rollback(conn)
        raise


def _page_subjects(
    conn: sqlite3.Connection, spec: uh.HandledTable, rows: Sequence[uh.PageRow]
) -> dict[str, tuple[object, ...]]:
    """The page's journal subjects, read outside any transaction; empty for other tables."""
    if spec.key_shape != uh.KEY_SUBJECTS:
        return {}
    op_ids = [_text(row.values.get("op_id")) for row in rows]
    return uh.fetch_operation_subjects(conn, [op_id for op_id in op_ids if op_id])


# --------------------------------------------------------------------------- decisions


@dataclass(frozen=True)
class _Decision:
    """One row this page may blank: the row, the keys it rests on and its op id if it has one."""

    spec: uh.HandledTable
    row: uh.PageRow
    keys: tuple[tuple[str, str], ...]
    op_id: str | None = None


def _decide(
    spec: uh.HandledTable,
    row: uh.PageRow,
    *,
    cutoff: datetime,
    oldest: datetime,
    subjects: Mapping[str, tuple[object, ...]],
) -> _Decision | None:
    """The row's decision, or None when the row is kept: bad time, unreadable key, other kind."""
    if not _times_eligible(spec, row, cutoff=cutoff, oldest=oldest):
        return None
    if spec.key_shape == uh.KEY_SUBJECTS:
        keys = _subject_keys(spec, row, subjects)
        return None if keys is None else _Decision(
            spec, row, keys, op_id=_text(row.values.get("op_id"))
        )
    keys = _column_keys(spec, row)
    return None if keys is None else _Decision(spec, row, keys)


def _times_eligible(
    spec: uh.HandledTable, row: uh.PageRow, *, cutoff: datetime, oldest: datetime
) -> bool:
    """Whether the row is new enough for this graph and entirely before the cutoff.

    The anchor (created/recorded) time must be at or after the graph's oldest item, or the graph
    may simply be younger than the row. Every present time must be before the cutoff: a row with
    one late time is still in use, so its older columns are not cleared either.
    """
    anchor = parse_instant(row.values.get(spec.anchor_column))
    if anchor is None or anchor < oldest:
        return False
    times: list[datetime] = []
    for column in spec.time_columns:
        raw = row.values.get(column)
        if raw is None and column != spec.anchor_column:
            continue
        parsed = parse_instant(raw)
        if parsed is None:
            return False
        times.append(parsed)
    return max(times) < cutoff


def _column_keys(
    spec: uh.HandledTable, row: uh.PageRow
) -> tuple[tuple[str, str], ...] | None:
    """The row's key columns as ``(stored spelling, stripped uuid)``, or None to keep the row.

    A single-key table keeps the row for a NULL or unreadable key. ``KEY_OPTIONAL`` ignores a
    NULL key (the row names only its other key) but still keeps the row for a non-NULL key that
    is not a uuid, including the empty string.
    """
    keys: list[tuple[str, str]] = []
    for column in spec.key_columns:
        raw = row.values.get(column)
        if raw is None:
            if spec.key_shape == uh.KEY_OPTIONAL:
                continue
            return None
        stripped = _uuid_text(raw)
        if stripped is None:
            return None
        keys.append((str(raw), stripped))
    return tuple(keys) if keys else None


def _subject_keys(
    spec: uh.HandledTable,
    row: uh.PageRow,
    subjects: Mapping[str, tuple[object, ...]],
) -> tuple[tuple[str, str], ...] | None:
    """The journal row's subjects as keys, or None when the row must be kept.

    Only a delete-kind row in a terminal state with at least one subject qualifies: a row that
    can still replay, a merge or split row whose snapshot is undo data, a row with no subject at
    all, and a row naming anything that is not a uuid are all kept.
    """
    if row.values.get("operation_kind") not in uh.DELETE_OPERATION_KINDS:
        return None
    if row.values.get("state") not in uh.TERMINAL_OPERATION_STATES:
        return None
    op_id = _text(row.values.get("op_id"))
    if op_id is None:
        return None
    op_subjects = subjects.get(op_id, ())
    if not op_subjects:
        return None
    keys: list[tuple[str, str]] = []
    for raw in (*op_subjects, *(row.values.get(name) for name in spec.key_columns)):
        if raw is None:
            continue
        stripped = _uuid_text(raw)
        if stripped is None:
            return None
        keys.append((str(raw), stripped))
    return tuple(keys)


def _uuid_text(raw: object) -> str | None:
    """The stripped text of ``raw`` when it is a uuid in its usual spelling, else None.

    The graph compares uuids as text, so another spelling (upper case, no hyphens, braces)
    could miss a live item; such a row is kept. Only values that parse are keys. Bytes (an undecodable read), numbers and text that is not a
    uuid -- a name, ``__non_episode__``, a ``pre-cf29`` marker, a ``cap-`` or ``rq-`` id -- are
    not keys, so the row that names them is kept.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    try:
        canonical = str(uuidlib.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return None
    return text if text == canonical else None


def _text(value: object) -> str | None:
    """The value when it is plain text; bytes and anything else are None."""
    return value if isinstance(value, str) else None


def _candidate_forms(
    decided: Sequence[_Decision],
) -> dict[str, frozenset[str]]:
    """Each candidate uuid mapped to every spelling it was stored as (raw and stripped)."""
    spellings: dict[str, set[str]] = {}
    for decision in decided:
        for raw, stripped in decision.keys:
            spellings.setdefault(stripped, set()).update((raw, stripped))
    return {uuid: frozenset(group) for uuid, group in spellings.items()}


# --------------------------------------------------------------------------- graph


def _graph_matches(
    graph_adapter: UnmatchedGraphQueries,
    forms: Mapping[str, frozenset[str]],
    *,
    stop: threading.Event,
) -> set[str]:
    """Candidates the graph still accounts for: live, related or reserved.

    Asked with the stripped uuid, in chunks of at most ``CHUNK_SIZE``, checking the stop flag
    before every call. Nothing is cached across pages: a graph answer is only true for the page
    that asked, and reusing an "unmatched" answer would outlive the evidence for it.
    """
    found: set[str] = set()
    ordered = sorted(forms)
    for start in range(0, len(ordered), uh.CHUNK_SIZE):
        chunk = tuple(ordered[start : start + uh.CHUNK_SIZE])
        found |= _graph_answer(graph_adapter.live_node_uuids, chunk, stop)
        found |= _graph_answer(graph_adapter.live_relationship_uuids, chunk, stop)
        found |= _graph_answer(graph_adapter.reserved_episode_uuids_among, chunk, stop)
    return found


def _graph_answer(
    ask: Callable[[list[str]], set[str]],
    chunk: tuple[str, ...],
    stop: threading.Event,
) -> set[str]:
    """One graph answer, which must be a set: None or a list raises instead of guessing."""
    if stop.is_set():
        raise _Stopped
    answer = ask(list(chunk))
    if not isinstance(answer, set):
        raise TypeError("a graph read did not return a set")
    return {str(value) for value in answer}


# --------------------------------------------------------------------------- writes


def _blank_rows(
    conn: sqlite3.Connection, decided: Iterable[_Decision], unmatched: set[str]
) -> None:
    """Blank every still-unmatched row's handled columns, one column at a time."""
    for decision in decided:
        if not _still_unmatched(conn, decision, unmatched):
            continue
        for column in decision.spec.content_columns:
            uh.blank_column(conn, decision.spec, decision.row, column)


def _still_unmatched(
    conn: sqlite3.Connection, decision: _Decision, unmatched: set[str]
) -> bool:
    """Whether every key the row rests on is still unmatched, read again in the transaction.

    A journal row's subjects are re-read here: a subject added after the graph answer, or one
    no longer recorded as unmatched, keeps the whole row.
    """
    if any(stripped not in unmatched for _raw, stripped in decision.keys):
        return False
    if decision.spec.key_shape != uh.KEY_SUBJECTS:
        return True
    if decision.op_id is None:
        return False
    current = uh.fetch_operation_subjects(conn, [decision.op_id]).get(decision.op_id, ())
    return _subjects_unmatched(current, unmatched)


def _subjects_unmatched(subjects: Sequence[object], unmatched: set[str]) -> bool:
    """Whether every re-read subject is an unmatched uuid; none at all keeps the row."""
    if not subjects:
        return False
    for subject in subjects:
        stripped = _uuid_text(subject)
        if stripped is None or stripped not in unmatched:
            return False
    return True


def _rollback(conn: sqlite3.Connection | None) -> None:
    """Discard an open transaction, tolerating a connection that never opened or is closed."""
    if conn is None:
        return
    with contextlib.suppress(sqlite3.Error):
        conn.rollback()


def _checkpoint_wal(db_path: Path) -> None:
    """Fold the WAL so blanked pages do not linger in it. Best effort: never fails the clear."""
    try:
        conn = connect_telemetry_db(db_path)
        try:
            # TRUNCATE waits out the busy handler while a reader holds an old snapshot.
            conn.execute("PRAGMA busy_timeout=250")
            for delay in (0.1, 0.2, 0.4, None):
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if row is not None and int(row[0]) == 0:
                    return
                if delay is None:
                    break
                time.sleep(delay)
        finally:
            conn.close()
        logger.warning("unmatched history clear: WAL checkpoint did not complete (busy reader)")
    except Exception as exc:  # a checkpoint must never fail a clear that succeeded
        logger.warning(
            "unmatched history clear: wal_checkpoint(TRUNCATE) failed: %s", type(exc).__name__
        )


# --------------------------------------------------------------------------- background


async def run_unmatched_history_clear_async(
    graph_adapter: UnmatchedGraphQueries,
    db_path: Path,
    *,
    batch_size: int = uh.CHUNK_SIZE,
) -> str:
    """Run the blocking clear off the event loop, stopping it cleanly on cancellation.

    On cancellation the stop flag is set and the worker's future is awaited (shielded, so a
    second cancellation cannot abandon the thread) before ``CancelledError`` is re-raised. A
    caller therefore closes graph and SQLite connections only once the worker has finished.
    """
    stop = threading.Event()
    future = asyncio.get_running_loop().run_in_executor(
        None,
        partial(
            run_unmatched_history_clear,
            graph_adapter,
            Path(db_path),
            stop=stop,
            batch_size=batch_size,
        ),
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stop.set()
        await _await_worker(future)
        raise


async def _await_worker(future: asyncio.Future[str]) -> None:
    """Wait out a cancelled run's worker thread, ignoring further cancellations of this task."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if future.done() and not future.cancelled():
        future.exception()  # retrieve it: the caller reports the cancellation instead
