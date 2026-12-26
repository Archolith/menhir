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

The sidecar does not know which graph its history is about. So the start that claims the clear
never clears: a start at least ``CLAIM_AGE`` later does, only if no other graph store was seen on
this sidecar and this graph still holds an item named by history from before the claim.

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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol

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
    "wait_out",
]

logger = logging.getLogger(__name__)

#: The clear ran to its end; the state row carries its done marker.
DONE = "done"
#: A previous run finished: nothing is read from the graph at all.
ALREADY_DONE = "already_done"
#: The stop flag was set: the page in flight was rolled back and no marker was written.
STOPPED = "stopped"
#: A precondition is missing (claim age, graph store, graph age, backfill): nothing was cleared.
NOT_DUE = "not_due"
#: Something failed: no done marker, the next start repeats the run.
FAILED = "failed"

#: How far before the run's start the cutoff is set: rows written since may still be in use.
CUTOFF_LAG = timedelta(hours=1)

#: How long after the claim the clear may run: time for another graph store to record itself.
CLAIM_AGE = timedelta(days=1)

#: How long a cancelled run waits for its worker. The worker clears nothing after the stop flag.
STOP_WAIT_S = 5.0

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
    marked done), ``"not_due"`` (a boundary could not be established; nothing was cleared) or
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
    """Record this graph store, claim the state row, then clear once every boundary holds."""
    if uh.fetch_done_at(conn) is not None:
        return ALREADY_DONE
    # First, so a start that is not due for any later reason still leaves its trace.
    identity = _record_identity(graph_adapter, conn)
    if identity is None:
        return NOT_DUE
    if not _ready_sidecar(conn, db_path):
        return NOT_DUE
    state = _claim_state(conn)
    if state.done_at is not None:
        return ALREADY_DONE
    cutoff = _stored_instant(state.cutoff)
    scan = partial(_decided_pages, conn, cutoff=cutoff, stop=stop, batch_size=batch_size)
    if not any(scan(oldest=_EPOCH)):
        # A new install: no row can ever become due, so the graph does not matter.
        uh.mark_done(conn, utc_now_iso())
        conn.commit()
        return DONE
    if not _store_is_settled(conn, state, identity):
        return NOT_DUE
    oldest = _oldest_before(graph_adapter, cutoff)
    if oldest is None or not _graph_knows_this_history(
        graph_adapter, scan(oldest=_EPOCH), stop=stop
    ):
        return NOT_DUE
    for decided in scan(oldest=oldest):
        _clear_page(conn, graph_adapter, decided, identity=identity, stop=stop)
    if stop.is_set():
        raise _Stopped
    uh.mark_done(conn, utc_now_iso())
    conn.commit()
    return DONE


def _ready_sidecar(conn: sqlite3.Connection, db_path: Path) -> bool:
    """Create every table the clear reads; False while the departed backfill has not finished."""
    _ready_schemas(db_path)
    uh.ensure_schema(conn)
    conn.commit()
    _require_source_tables(conn)
    if _backfill_marker_present(conn):
        return True
    logger.warning(
        "unmatched history clear not due: the departed_subjects backfill has not finished"
    )
    return False


def _stored_instant(text: str) -> datetime:
    """A time this clear stored itself; an unreadable one fails the run."""
    instant = parse_instant(text)
    if instant is None:
        raise ValueError("a stored time is not an instant")
    return instant


def _record_identity(
    graph_adapter: UnmatchedGraphQueries, conn: sqlite3.Connection
) -> str | None:
    """Record and return this graph store's encoded identity, or None when it is unknown."""
    raw = graph_adapter.snapshot_store_identity()
    if raw is None:
        logger.warning("unmatched history clear not due: the graph store identity is unknown")
        return None
    identity = json.dumps(raw)
    uh.record_store(conn, identity, utc_now_iso())
    conn.commit()
    return identity


def _store_is_settled(
    conn: sqlite3.Connection, state: uh.ClearState, identity: str
) -> bool:
    """Whether only this graph store used the sidecar, and others had time to show up.

    The sidecar's path does not depend on the graph, so the first graph to start may not be the
    one its history is about. The wait only gives another graph a chance to record itself.
    """
    if not uh.only_store_seen(conn, identity):
        logger.warning(
            "unmatched history clear not due: more than one graph store has used this sidecar"
        )
        return False
    if datetime.now(UTC) - _stored_instant(state.started_at) < CLAIM_AGE:
        logger.info("unmatched history clear not due: it was claimed less than a day ago")
        return False
    return True


def _graph_knows_this_history(
    graph_adapter: UnmatchedGraphQueries,
    pages: Iterable[Sequence[_Decision]],
    *,
    stop: threading.Event,
) -> bool:
    """Whether a live node of this graph is named by a row from before the claim.

    Only random (version 4) uuids count: one derived from a name can exist in two graphs.
    """
    for decided in pages:
        names = sorted(
            uuid for uuid in _candidate_forms(decided) if uuidlib.UUID(uuid).version == 4
        )
        for chunk in uh.chunks(names):
            if _graph_answer(graph_adapter.live_node_uuids, chunk, stop):
                return True
    logger.warning(
        "unmatched history clear not due: this graph holds no item the older history names"
    )
    return False


def _decided_pages(
    conn: sqlite3.Connection,
    *,
    cutoff: datetime,
    oldest: datetime,
    stop: threading.Event,
    batch_size: int,
) -> Iterator[list[_Decision]]:
    """Each non-empty page of rows that could be cleared, judged from the sidecar alone.

    Every handled table is paged by rowid. A page is read in full with no transaction open.
    """
    for spec in uh.HANDLED_TABLES:
        after = 0
        while True:
            if stop.is_set():
                raise _Stopped
            rows = uh.fetch_page(conn, spec, after, batch_size)
            if not rows:
                break
            subjects = _page_subjects(conn, spec, rows)
            decisions = (
                _decide(spec, row, cutoff=cutoff, oldest=oldest, subjects=subjects)
                for row in rows
            )
            if decided := [decision for decision in decisions if decision is not None]:
                yield decided
            after = rows[-1].rowid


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


def _claim_state(conn: sqlite3.Connection) -> uh.ClearState:
    """Insert the state row if this run is the first, commit, then read the stored one.

    Two processes can start at once: ``INSERT OR IGNORE`` on the fixed id lets the first writer
    win, and this always reads the stored row, so a retry reuses the cutoff the first run chose
    rather than moving it.
    """
    started_at = utc_now_iso()
    started = parse_instant(started_at)
    if started is None:
        raise ValueError("clock produced an unreadable timestamp")
    uh.insert_state(conn, started_at=started_at, cutoff=(started - CUTOFF_LAG).isoformat())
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


def _clear_page(
    conn: sqlite3.Connection,
    graph_adapter: UnmatchedGraphQueries,
    decided: Sequence[_Decision],
    *,
    identity: str,
    stop: threading.Event,
) -> None:
    """Ask the graph about one decided page, then blank what is unmatched in one transaction.

    The page is read, decoded and asked about with NO transaction open, so no other process is
    ever waiting on this one's write lock. Only the short blanking transaction takes the lock,
    and it re-reads the SQLite sources first: an item that left the graph between the graph
    answer and this UPDATE already has a departed record by then, and is kept.
    """
    forms = _candidate_forms(decided)
    live = _graph_matches(graph_adapter, forms, stop=stop)
    # Shutdown may close the graph once stop is set; asking again could reopen it.
    if stop.is_set():
        raise _Stopped
    # Asked after the answers: a store swapped under a running server must not be believed.
    if json.dumps(graph_adapter.snapshot_store_identity()) != identity:
        raise RuntimeError("the graph store changed during the clear")
    if stop.is_set():
        raise _Stopped
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not uh.only_store_seen(conn, identity):
            raise RuntimeError("another graph store started on this sidecar during the clear")
        unmatched = set(forms) - live - uh.sqlite_matches(conn, forms)
        unmatched -= uh.undoable_matches(conn, forms)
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
    could miss a live item; such a row is kept. Bytes (an undecodable read), numbers and text
    that is not a uuid -- a name, ``__non_episode__``, a ``pre-cf29`` marker, a ``cap-`` or ``rq-`` id -- are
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
    """Run the blocking clear off the event loop, stopping it on cancellation.

    On cancellation the stop flag is set and the worker is given ``STOP_WAIT_S`` before
    ``CancelledError`` is re-raised. A worker still inside a graph call by then writes nothing:
    it checks the flag after every answer and before its transaction. It has its own daemon
    thread because the event loop and the interpreter both wait for executor threads on exit.
    """
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()

    def _finish(status: str) -> None:
        if not future.done():
            future.set_result(status)

    def _work() -> None:
        status = run_unmatched_history_clear(
            graph_adapter, Path(db_path), stop=stop, batch_size=batch_size
        )
        with contextlib.suppress(RuntimeError):  # the loop closed while a graph call was stuck
            loop.call_soon_threadsafe(_finish, status)

    threading.Thread(target=_work, name="menhir-unmatched-history", daemon=True).start()
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stop.set()
        if not await wait_out(future, STOP_WAIT_S):
            logger.warning("unmatched history clear is still in a graph call; not waiting for it")
        raise


async def wait_out(future: asyncio.Future[Any], limit_s: float) -> bool:
    """Wait up to ``limit_s`` for ``future``, even if cancelled meanwhile; True once it is done.

    Never cancels ``future`` and never raises its result.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_s
    while not future.done() and (remaining := deadline - loop.time()) > 0:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({future}, timeout=remaining)
    if future.done() and not future.cancelled():
        future.exception()  # retrieve it, so it is not reported as never read
    return future.done()
