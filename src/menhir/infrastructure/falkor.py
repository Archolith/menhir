"""Internal FalkorDBLite repository. Native queries only; not a Neo4j compatibility layer.

Instants use Graphiti's UTC ISO string representation, with Python microsecond precision.
Callers bind canonical instants explicitly; execute never translates queries or stored values.
This backend is not yet selectable by production configuration.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, RLock
import time
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, TypeVar
from uuid import uuid4

from menhir.domain.temporal import parse_iso8601
from menhir.infrastructure.graph_telemetry import log_graph_execution
from menhir.infrastructure.neo4j import SagaOwnershipRevoked, _revocation

if TYPE_CHECKING:
    from menhir.infrastructure.falkor_publish_undo import JournalState, PublishUndoJournal
    from menhir.infrastructure.structure_write_fence import WriteAttribution

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

try:  # POSIX exclusive file locking
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:  # Windows exclusive file locking
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]


def decode_instant(value: datetime | str) -> datetime:
    """Decode an instant without discarding offset or sub-microsecond precision."""
    if not isinstance(value, (datetime, str)):
        raise TypeError("Falkor instant must be a datetime or ISO timestamp")
    if isinstance(value, str) and re.search(r"\.\d{7,}", value):
        raise ValueError("Falkor instant exceeds the shared microsecond precision")
    parsed = value if isinstance(value, datetime) else parse_iso8601(value)
    if parsed is None:
        raise ValueError("invalid Falkor instant")
    # Matches Graphiti ensure_utc and Menhir's existing naive-time convention.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def encode_instant(value: datetime | str) -> str:
    """Canonical UTC spelling shared with the pinned Graphiti Falkor driver."""
    return decode_instant(value).isoformat()


def repair_key(
    operation_id: str, kind: str, namespace: str | None, subject: str | None = None
) -> str:
    """Native-only repair identity; null and every non-null namespace stay distinct."""
    parts = [operation_id, kind, "N" if namespace is None else "V" + namespace]
    if subject is not None:
        parts.append(subject)
    return "fn1:" + "\x1f".join(parts)


def repair_key_expression(
    operation: str, kind: str, namespace: str, subject: str | None = None
) -> str:
    """Cypher counterpart of repair_key, using trusted owner expressions, never user text."""
    expression = (
        f"'fn1:' + {operation} + '\u001f' + {kind} + '\u001f' + "
        f"CASE WHEN {namespace} IS NULL THEN 'N' ELSE 'V' + {namespace} END"
    )
    if subject is not None:
        expression += f" + '\u001f' + {subject}"
    return f"({expression})"


class NamespaceFenceLocks:
    """Per-namespace mutual exclusion for single-owner FalkorDBLite erasure and publish fences.

    Keys are normalized (blank/None -> 'default'), deduplicated, and always acquired in sorted
    order to prevent deadlocks across multi-namespace seals. Sync callers use ``hold()`` on
    worker threads; async callers use ``hold_async()`` so the event loop is never blocked.
    """

    def __init__(self) -> None:
        self._guard = Lock()
        self._locks: dict[str, Lock] = {}

    @staticmethod
    def normalize_keys(keys: Iterable[str | None]) -> tuple[str, ...]:
        normalized = {
            (str(key).strip() or "default") if key is not None else "default"
            for key in keys
        }
        return tuple(sorted(normalized))

    def _locks_for(self, ordered_keys: tuple[str, ...]) -> list[Lock]:
        with self._guard:
            return [self._locks.setdefault(key, Lock()) for key in ordered_keys]

    @contextmanager
    def hold(self, keys: Iterable[str | None], *, deadline: float | None = None) -> Iterator[tuple[str, ...]]:
        ordered = self.normalize_keys(keys)
        acquired: list[Lock] = []
        try:
            for lock in self._locks_for(ordered):
                if deadline is None:
                    lock.acquire()
                elif not lock.acquire(timeout=max(0.0, deadline - monotonic())):
                    raise TimeoutError("Falkor fence deadline expired")
                acquired.append(lock)
            yield ordered
        finally:
            for lock in reversed(acquired):
                lock.release()

    @asynccontextmanager
    async def hold_async(self, keys: Iterable[str | None]) -> AsyncIterator[tuple[str, ...]]:
        ordered = self.normalize_keys(keys)
        acquired: list[Lock] = []

        def _acquire_cancellable(
            lock: Lock,
            handoff_lock: Lock,
            state: dict[str, bool],
        ) -> bool:
            lock.acquire()
            with handoff_lock:
                if state["cancelled"]:
                    lock.release()
                    return False
                state["owned"] = True
                return True

        try:
            for lock in self._locks_for(ordered):
                handoff_lock = Lock()
                state = {"cancelled": False, "owned": False}
                try:
                    await asyncio.to_thread(_acquire_cancellable, lock, handoff_lock, state)
                except BaseException:
                    with handoff_lock:
                        state["cancelled"] = True
                        if state["owned"]:
                            acquired.append(lock)
                            state["owned"] = False
                    raise
                with handoff_lock:
                    if state["owned"]:
                        acquired.append(lock)
                        state["owned"] = False
            yield ordered
        finally:
            for lock in reversed(acquired):
                lock.release()


class _FalkorQueryResult:
    """Minimal result adapter exposing ``.data()`` for ``publish_fence._tx_run``."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def data(self) -> list[dict[str, Any]]:
        return list(self._rows)


def _rows_from_falkor_result(result: Any) -> list[dict[str, Any]]:
    if result is None or not getattr(result, "header", None):
        return []
    columns = [column[1] for column in result.header]
    return [dict(zip(columns, row, strict=True)) for row in result.result_set]


def _extract_publish_fence(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any | None:
    candidate = kwargs.get("publish_fence")
    if candidate is not None and getattr(candidate, "claim", None) is not None:
        return candidate
    for item in args:
        claim = getattr(item, "claim", None)
        if claim is not None and hasattr(claim, "namespace_key") and hasattr(claim, "q_uuid"):
            return item
    return None


def _extract_fence_episode_uuid(fence: Any, kwargs: dict[str, Any]) -> str | None:
    explicit = kwargs.get("fence_episode_uuid")
    if explicit:
        return str(explicit)
    claim = getattr(fence, "claim", None)
    reserved = getattr(claim, "reserved_twin_uuid", None)
    return str(reserved) if reserved else None


def _strip_nul_bytes(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {key: _strip_nul_bytes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_nul_bytes(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_strip_nul_bytes(item) for item in value)
    return value


def _build_shared_falkor_session_class(base_cls: type, repo: FalkorLiteRepository) -> type:
    """Wrap ``FalkorDriverSession`` with ``.data()`` results and namespace-fenced ``execute_write``."""

    class _SharedFalkorSession(base_cls):  # type: ignore[valid-type,misc]
        _falkor_repo = repo

        publish_undo: PublishUndoJournal | None = None

        async def _journaled_query(self, cypher: str, params: dict[str, Any]) -> object:
            return await _journaled_statement(self.graph, self.publish_undo, cypher, params)

        async def query_rows(self, cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return _rows_from_falkor_result(await self.graph.query(cypher, params))

        async def run(self, query: str | list, **kwargs: Any) -> _FalkorQueryResult:
            from graphiti_core.utils.datetime_utils import convert_datetimes_to_strings

            if isinstance(query, list):
                for cypher, params in query:
                    clean = _strip_nul_bytes(convert_datetimes_to_strings(params))
                    await self._journaled_query(str(cypher), clean)
                return _FalkorQueryResult([])
            clean = _strip_nul_bytes(convert_datetimes_to_strings(dict(kwargs)))
            result = await self._journaled_query(str(query), clean)
            return _FalkorQueryResult(_rows_from_falkor_result(result))

        async def execute_write(self, func: Any, *args: Any, **kwargs: Any) -> Any:
            fence = _extract_publish_fence(args, kwargs)
            if fence is None:
                return await func(self, *args, **kwargs)
            claim = fence.claim
            episode_uuid = _extract_fence_episode_uuid(fence, kwargs)
            from menhir.infrastructure.publish_fence import PublishFenced, claim_lock_key

            namespace_key = claim_lock_key(repo, claim, error=PublishFenced)
            async with repo.fence_locks.hold_async([namespace_key]):
                if not episode_uuid:
                    # No reserved twin: nothing to tell a committed publish from a failed one.
                    return await func(self, *args, **kwargs)
                return await _run_journaled_publish(
                    repo,
                    self,
                    str(claim.q_uuid),
                    episode_uuid,
                    namespace_key,
                    lambda: func(self, *args, **kwargs),
                )

    return _SharedFalkorSession


class _AsyncGraph(Protocol):
    async def query(self, cypher: str, params: dict[str, Any]) -> object: ...


async def _journaled_statement(
    graph: _AsyncGraph, journal: PublishUndoJournal | None, cypher: str, params: dict[str, Any]
) -> object:
    """Run one statement; inside a fenced publish, journal what it addresses before and after.

    A cancel does not abandon a statement already sent: it is awaited (for a bounded time) and
    read back, so the undo that follows knows what it did.
    """
    from menhir.infrastructure.falkor_publish_undo import JournalUnwritable
    from menhir.infrastructure.publish_fence import PublishFenced

    try:
        stmt = await journal.before(params) if journal is not None else 0
    except JournalUnwritable as exc:
        raise PublishFenced("undo_journal_unwritable") from exc
    sent = asyncio.ensure_future(graph.query(cypher, params))
    if journal is None:
        return await sent  # a cancel cancels the statement, as before
    try:
        result = await asyncio.shield(sent)
    except asyncio.CancelledError:
        await _settle(sent)
        if sent.done() and not sent.cancelled() and sent.exception() is None:
            await asyncio.shield(journal.after(stmt))
        elif sent.done() and not sent.cancelled() and _is_server_refusal(sent.exception()):
            journal.refused(stmt)
        raise
    except BaseException as exc:
        if _is_server_refusal(exc):
            journal.refused(stmt)
        raise
    await journal.after(stmt)
    return result


_IN_FLIGHT_WAIT_S = 30.0


async def _settle(sent: asyncio.Future[object]) -> None:
    """Wait, through further cancels, for a statement already sent, up to ``_IN_FLIGHT_WAIT_S``."""
    deadline = time.monotonic() + _IN_FLIGHT_WAIT_S
    while not sent.done():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sent.cancel()  # left pending: the undo re-reads it after its write barrier
            return
        try:
            await asyncio.wait({sent}, timeout=remaining)
        except asyncio.CancelledError:
            continue
    if not sent.cancelled():
        sent.exception()  # retrieved, so it is not logged as never retrieved


def _is_server_refusal(exc: BaseException | None) -> bool:
    """The server answered with an error: a FalkorDB command is atomic, so it changed nothing."""
    return exc is not None and any(cls.__name__ == "ResponseError" for cls in type(exc).__mro__)


class _JournaledSession(Protocol):
    publish_undo: PublishUndoJournal | None

    async def query_rows(self, cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]: ...


_UNDO_ATTEMPTS = 3


async def _to_completion(work: Callable[[], _T]) -> _T:
    """Run blocking ``work`` in a thread and wait for it even through cancellation.

    The caller holds the namespace fence lock; leaving before the undo finishes would let another
    publish in while it is half done. A cancel is re-raised once the work has finished.
    """
    task = asyncio.ensure_future(asyncio.to_thread(work))
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError
    return task.result()


_UNDO_QUERY_TIMEOUT_S = 30.0

#: Undos that failed with no journal file, by repository and namespace: they hold the namespace
#: for this process the way a file does (a restart loses them; the startup sweep then removes
#: the unlinked twin, but other writes of that publish may stay).
_UNFILED_UNDOS: dict[tuple[int, str], list[JournalState]] = {}
_UNFILED_GUARD = Lock()


def _undo_query(repo: FalkorLiteRepository) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """Undo queries are bounded, so an undo cannot hold the namespace lock (or shutdown) forever."""
    return partial(repo.execute, timeout_s=_UNDO_QUERY_TIMEOUT_S)


def _finish_namespace_journals(repo: FalkorLiteRepository, namespace_key: str) -> str | None:
    """Finish undos a failed undo left in this namespace. Returns why a publish must still wait.

    The caller holds the namespace fence lock.
    """
    from menhir.infrastructure.falkor_publish_undo import (
        UNDO_FAILURE_LIMIT,
        finish_journals,
        namespace_hold_reason,
        namespace_journals,
        undo_publish,
    )

    key = (id(repo), namespace_key)
    with _UNFILED_GUARD:
        unfiled = list(_UNFILED_UNDOS.get(key, ()))
    left: list[JournalState] = []
    for state in unfiled:
        try:
            undo_publish(state, _undo_query(repo), _twin_cleanup(repo))
        except Exception:
            state.failed_attempts += 1
            logger.exception("Falkor publish undo with no journal file failed again for %s", state.q_uuid)
            left.append(state)
    with _UNFILED_GUARD:
        if left:
            _UNFILED_UNDOS[key] = left
        else:
            _UNFILED_UNDOS.pop(key, None)
    paths = namespace_journals(repo.path, namespace_key)
    if paths:
        counts = finish_journals(paths, _undo_query(repo), _twin_cleanup(repo))
        logger.info("Falkor publish undo journals finished in namespace %s: %s", namespace_key, counts)
    reason = namespace_hold_reason(repo.path, namespace_key)
    if reason is None and left:
        failed = any(state.failed_attempts >= UNDO_FAILURE_LIMIT for state in left)
        reason = "rollback_failed" if failed else "rollback_pending"
    return reason


def finish_namespace_undos(repo: FalkorLiteRepository, namespace_key: str, *, wait_s: float) -> str | None:
    """Before a paid extraction: finish this namespace's unfinished undos, or say why to wait.

    Waits at most ``wait_s`` for the namespace lock. When a publish holds it, returns None: that
    publish runs the same check under the lock, so nothing commits on top of an unfinished undo.
    """
    try:
        with repo.fence_locks.hold([namespace_key], deadline=monotonic() + wait_s):
            return _finish_namespace_journals(repo, namespace_key)
    except TimeoutError:
        return None


def _twin_cleanup(repo: FalkorLiteRepository) -> Callable[[str, str], object]:
    return lambda q_uuid, twin_uuid: cleanup_unlinked_twin(repo, q_uuid=q_uuid, episode_uuid=twin_uuid)


async def _run_journaled_publish(
    repo: FalkorLiteRepository,
    session: _JournaledSession,
    q_uuid: str,
    episode_uuid: str,
    namespace_key: str,
    publish: Callable[[], Awaitable[_T]],
) -> _T:
    """Run one fenced publish under an undo journal; undo it on any failure or veto (#1347).

    Runs under the namespace fence lock. A publish never starts on top of an unfinished undo in
    its namespace: that undo is finished first, or the publish is vetoed until it can be.
    """
    from menhir.infrastructure.falkor_publish_undo import PublishUndoJournal
    from menhir.infrastructure.publish_fence import PublishFenced

    reason = await _to_completion(lambda: _finish_namespace_journals(repo, namespace_key))
    if reason is not None:
        raise PublishFenced(reason)
    journal = PublishUndoJournal(
        session.query_rows, q_uuid=q_uuid, twin_uuid=episode_uuid, namespace=namespace_key, db_path=repo.path
    )
    session.publish_undo = journal
    try:
        result = await publish()
    except BaseException:
        session.publish_undo = None
        await _undo_failed_publish(repo, journal)
        raise
    session.publish_undo = None
    journal.discard()  # logs, never raises: the publish has committed
    return result


async def _undo_failed_publish(repo: FalkorLiteRepository, journal: PublishUndoJournal) -> None:
    """Undo a failed or vetoed publish, as a Neo4j transaction would (#1347), retrying here.

    If every attempt fails the journal stays: the next publish in this namespace finishes it first
    (until then it is vetoed with ``rollback_pending``), and so does the next start.
    """
    from menhir.infrastructure.falkor_publish_undo import undo_publish

    state = journal.state

    def work() -> None:
        for attempt in range(1, _UNDO_ATTEMPTS + 1):
            try:
                undo_publish(state, _undo_query(repo), _twin_cleanup(repo), journal.append)
            except Exception:
                logger.exception(
                    "Falkor publish undo attempt %d failed for q_uuid=%s episode_uuid=%s",
                    attempt,
                    state.q_uuid,
                    state.twin_uuid,
                )
                if attempt < _UNDO_ATTEMPTS:
                    time.sleep(0.2 * attempt)
                continue
            journal.discard()  # here, so a cancel that interrupts the wait cannot skip it
            return
        event = {"undo_failed": True}
        journal.append(event)
        state.apply(event)
        if journal.memory_only:
            logger.error(
                "Falkor publish undo failed for q_uuid=%s episode_uuid=%s with no journal file; "
                "its namespace waits on it in this process",
                state.q_uuid,
                state.twin_uuid,
            )
            with _UNFILED_GUARD:
                _UNFILED_UNDOS.setdefault((id(repo), state.namespace), []).append(state)

    await _to_completion(work)


_CLEANUP_UNLINKED_TWIN_CYPHER = """
MATCH (q:Episodic {uuid: $q_uuid})
WHERE q.resolved_episode_uuid IS NULL OR q.resolved_episode_uuid <> $episode_uuid
OPTIONAL MATCH (g:Episodic {uuid: $episode_uuid})
WHERE g.processing_state IS NULL
WITH q, g
CALL {
    WITH g
    OPTIONAL MATCH ()-[r:RELATES_TO]->()
    WHERE g IS NOT NULL AND r.episodes = [$episode_uuid]
    DELETE r
    RETURN count(r) AS pruned_edges
}
WITH q, g, pruned_edges
CALL {
    WITH g
    OPTIONAL MATCH ()-[r:RELATES_TO]->()
    WHERE g IS NOT NULL AND $episode_uuid IN coalesce(r.episodes, [])
    SET r.episodes = [ep IN r.episodes WHERE ep <> $episode_uuid]
    RETURN count(r) AS scrubbed_edges
}
FOREACH (_ IN CASE WHEN g IS NULL THEN [] ELSE [1] END | DETACH DELETE g)
RETURN CASE WHEN g IS NULL THEN 0 ELSE 1 END AS twins_deleted, pruned_edges
"""

_SWEEP_UNLINKED_RESERVED_TWINS_CYPHER = """
MATCH (q:Episodic)
WHERE q.processing_state IS NOT NULL
  AND q.reserved_twin_uuids IS NOT NULL
  AND size(q.reserved_twin_uuids) > 0
RETURN q.uuid AS q_uuid,
       q.resolved_episode_uuid AS resolved,
       q.reserved_twin_uuids AS reserved,
       coalesce(q.namespace, q.group_id, 'default') AS namespace_key
"""


def cleanup_unlinked_twin(
    repo: FalkorLiteRepository,
    *,
    q_uuid: str,
    episode_uuid: str,
) -> dict[str, int]:
    """Delete an unlinked Graphiti twin and its exclusive RELATES_TO edges after a failed publish.

    Safe to call at any time: if ``q.resolved_episode_uuid == episode_uuid`` (publish already
    linked), the query matches zero rows and leaves the graph untouched. Shared Entity nodes
    are never deleted.
    """
    rows = repo.execute(
        _CLEANUP_UNLINKED_TWIN_CYPHER,
        {"q_uuid": q_uuid, "episode_uuid": episode_uuid},
    )
    if not rows:
        return {"twins_deleted": 0, "pruned_edges": 0}
    return {
        "twins_deleted": int(rows[0].get("twins_deleted") or 0),
        "pruned_edges": int(rows[0].get("pruned_edges") or 0),
    }


def sweep_unlinked_reserved_twins(repo: FalkorLiteRepository) -> dict[str, int]:
    """Startup crash-recovery sweep: clean up unlinked reserved twins left by a mid-publish crash."""
    rows = repo.execute(_SWEEP_UNLINKED_RESERVED_TWINS_CYPHER)
    twins_deleted = 0
    pruned_edges = 0
    for row in rows:
        q_uuid = row.get("q_uuid")
        resolved = row.get("resolved")
        reserved = list(row.get("reserved") or [])
        namespace_key = str(row.get("namespace_key") or "").strip() or "default"
        if not q_uuid:
            continue
        for twin_uuid in reserved:
            if not twin_uuid or twin_uuid == resolved:
                continue
            with repo.fence_locks.hold([namespace_key]):
                cleaned = cleanup_unlinked_twin(
                    repo,
                    q_uuid=str(q_uuid),
                    episode_uuid=str(twin_uuid),
                )
            twins_deleted += cleaned["twins_deleted"]
            pruned_edges += cleaned["pruned_edges"]
    return {"twins_deleted": twins_deleted, "pruned_edges": pruned_edges}


class FalkorStoreBusy(RuntimeError):
    """Another local owner holds the embedded graph's file lock."""


@dataclass
class FalkorLiteRepository:
    """Own one Lite server; direct queries and Graphiti share its socket and graph.

    Close the Graphiti client before closing this owner, as the runtime already does for Neo4j.
    Transport failures are never retried, even for callers permitting re-execution. Arbitrary
    multi-statement callbacks are refused before invocation; atomic operations need native owners.
    """

    #: Read by ``cypher_dialect.dialect_for``, which cannot import this module (import cycle).
    cypher_engine: ClassVar[str] = "falkor"

    path: Path
    database: str = "menhir"
    fence_locks: NamespaceFenceLocks = field(default_factory=NamespaceFenceLocks, init=False, repr=False)
    _db: Any = field(default=None, init=False, repr=False)
    _driver: Any = field(default=None, init=False, repr=False)
    _lock: Any = field(default_factory=RLock, init=False, repr=False)
    _lock_fd: int | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _snapshot_identity_needs_save: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.path = Path(self.path).resolve()
        if not self.database.strip():
            raise ValueError("Falkor graph name must not be blank")

    def __enter__(self) -> FalkorLiteRepository:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close(force=True)

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _acquire_file_lock(self) -> None:
        if self._lock_fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.lock_path
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            elif _msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\x00")
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            os.close(fd)
            raise FalkorStoreBusy(f"Falkor database lock is already held: {lock_file}") from exc
        self._lock_fd = fd

    def _release_file_lock(self) -> None:
        fd = self._lock_fd
        if fd is None:
            return
        self._lock_fd = None
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            elif _msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _get_db(self) -> Any:
        with self._lock:
            if self._closed:
                raise RuntimeError("Falkor repository is closed")
            if self._db is None:
                from redis.backoff import NoBackoff
                from redis.retry import Retry
                from redislite.falkordb_client import FalkorDB

                self._acquire_file_lock()
                try:
                    self._db = FalkorDB(str(self.path), retry=Retry(NoBackoff(), 0))
                except Exception:
                    self._release_file_lock()
                    raise
            return self._db

    @contextmanager
    def frozen_snapshot_copy(self, destination: Path) -> Iterator[None]:
        """Hold the offline source lock for the lifetime of the private copy."""
        with self._lock:
            if self._db is not None:
                raise RuntimeError("close the embedded graph before copying its snapshot")
            self._acquire_file_lock()
            try:
                if not self.path.is_file():
                    raise ValueError("the embedded snapshot must be an existing RDB file")
                shutil.copyfile(self.path, destination)
                yield
            finally:
                self._release_file_lock()

    def snapshot_store_identity(self, *, create: bool = True) -> tuple[str, str]:
        """Return the persisted identity of this named graph, including after an RDB copy."""
        key = f"menhir:internal:snapshot-identity:v1:{self.database}"
        with self._lock:
            if not create and self._db is None:
                self._acquire_file_lock()
                if not self.path.is_file():
                    self._release_file_lock()
                    raise ValueError("the embedded snapshot must be an existing RDB file")
            client = self._get_db().client
            stored = client.get(key)
            if stored is None:
                if not create:
                    raise ValueError("the embedded snapshot has no persisted store identity")
                # Keep the identity in the RDB outside the graph so an empty replay target
                # remains empty. Save before an approval or a file copy can rely on it.
                self._snapshot_identity_needs_save = True
                created_at = encode_instant(datetime.now(UTC))
                client.set(key, f"{uuid4().hex}@{created_at}", nx=True)
                stored = client.get(key)

            if isinstance(stored, bytes):
                stored = stored.decode("ascii")
            if not isinstance(stored, str):
                raise ValueError("Falkor snapshot store identity is missing or invalid")
            token, _, created_at = stored.partition("@")
            if not re.fullmatch(r"[0-9a-f]{32}", token) or encode_instant(created_at) != created_at:
                raise ValueError("Falkor snapshot store identity is invalid")
            if self._snapshot_identity_needs_save:
                if not client.save():
                    raise OSError("Falkor snapshot store identity could not be saved")
                self._snapshot_identity_needs_save = False
            return f"falkor:{token}", created_at

    def persist_snapshot(self) -> None:
        """Save an offline replay target while its repository owns the file lock."""
        with self._lock:
            if not self._get_db().client.save():
                raise OSError("the embedded replay target could not be saved")

    def graphiti_driver(self) -> Any:
        """Create the existing async provider on this server, not a second embedded runtime."""
        with self._lock:
            db = self._get_db()
            if self._driver is None:
                from falkordb.asyncio import FalkorDB
                from graphiti_core.driver.falkordb_driver import FalkorDriver, FalkorDriverSession
                from redis.asyncio.retry import Retry
                from redis.backoff import NoBackoff

                # The SDK first runs a synchronous INFO probe with the supplied connection
                # options. Install its async retry policy only after that constructor returns.
                client = FalkorDB(unix_socket_path=db.client.socket_file)
                client.connection.set_retry(Retry(NoBackoff(), 0))
                session_cls = _build_shared_falkor_session_class(FalkorDriverSession, self)

                class SharedGraphDriver(FalkorDriver):
                    """Menhir tenants are group_id properties within the owned graph."""

                    def clone(self, database: str) -> Any:
                        # Graphiti requests a database clone for each logical group. Menhir's
                        # direct repositories and policy joins must see those same records.
                        return self

                    def session(self, database: str | None = None) -> Any:
                        graph_name = database or self._database
                        return session_cls(self.client.select_graph(graph_name))

                self._driver = SharedGraphDriver(falkor_db=client, database=self.database)
            return self._driver

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        should_continue: Any = None,
        safe_to_reexecute: bool = False,
    ) -> list[dict[str, Any]]:
        """Execute one native atomic command; retain ambiguity and ownership protections."""
        timeout_ms = None
        if timeout_s is not None:
            if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
                raise ValueError("Falkor timeout must be positive and finite")
            timeout_ms = math.ceil(timeout_s * 1000)
        graph = self._get_db().select_graph(self.database)
        for predicate in (_revocation.get(), should_continue):
            if predicate is not None and not predicate():
                raise SagaOwnershipRevoked("ownership lost before Falkor dispatch")
        from graphiti_core.utils.datetime_utils import convert_datetimes_to_strings

        # No retry is safer than automatic replay after an ambiguous socket failure. The permission
        # to re-execute is accepted for interface compatibility, not interpreted as a requirement.
        try:
            result = graph.query(query, convert_datetimes_to_strings(params or {}), timeout=timeout_ms)
            rows = _rows_from_falkor_result(result)
        except Exception as exc:
            log_graph_execution("falkor", query, "error", error_class=type(exc).__name__)
            raise
        log_graph_execution("falkor", query, "success", rows=len(rows))
        return rows

    def execute_write(self, work: Any, *, timeout_s: float | None = None) -> Any:
        _ = (work, timeout_s)
        # Named missing-operation error (#1254): callers that distinguish capability gaps
        # from transient failures must be able to see this one. Lazy import: graph_backend
        # is above this module in the import graph only under TYPE_CHECKING.
        from menhir.infrastructure.graph_backend import GraphOperationNotImplemented

        raise GraphOperationNotImplemented("falkor", "execute_write")

    def execute_atomic_writes(self, work: Callable[[Any], _T], *, timeout_s: float | None = None) -> _T:
        """Run a callback of blind writes as one atomic native command.

        Opt-in, and deliberately separate from ``execute_write``: the callback IS run, in
        capture mode, so it must do nothing outside the graph. A host that needs reads,
        write results, or non-graph side effects must keep using an operation-specific
        native command instead.

        The captured statements are composed into ONE command, so a failed postcondition
        rolls back every write. Anything that cannot be folded in is refused before any
        write is dispatched. See ``falkor_atomic`` for the composition contract.
        """
        from menhir.infrastructure.falkor_atomic import (
            FalkorAtomicWriteRolledBack,
            FalkorWritePlan,
            compose_atomic_write,
        )

        plan = FalkorWritePlan(reader=lambda query, params: self.execute(query, params))
        outcome = work(plan)
        if not plan.steps:
            return outcome
        query, params = compose_atomic_write(plan.steps, plan.reads)
        if plan.lock_keys:
            with self.fence_locks.hold(plan.lock_keys):
                rows = self.execute(query, params, timeout_s=timeout_s)
        else:
            rows = self.execute(query, params, timeout_s=timeout_s)
        if rows != [{"committed": 1}]:
            # A stale snapshot leaves no rows flowing, so no write step ran.
            raise FalkorAtomicWriteRolledBack(
                "the atomic write committed nothing: a snapshot or guard no longer held"
            )
        return outcome

    def publish_project(
        self, claim: Any, scan: Any, session_id: str, user_id: str,
        observation_at: int | None = None,
        attribution: WriteAttribution | None = None,
    ) -> dict[str, int]:
        """Publish this specific structure operation in one guarded native command."""
        from menhir.infrastructure.structure_write_fence import (
            StaleStructureScan,
            StructureNameOwned,
            _name_owner_message,
            raise_if_stale_observation,
            raise_if_structure_renamed,
            structure_name_owners,
        )

        query, params = _project_publication_statement(
            self, claim, scan, session_id, user_id, observation_at=observation_at,
            attribution=attribution,
        )
        rows = self.execute(query, params)
        if not rows:
            owners = structure_name_owners(self, str(scan.name), claim.project_id)
            if owners:
                raise StructureNameOwned(
                    _name_owner_message(str(scan.name), claim.project_id, owners)
                )
            raise_if_structure_renamed(self, str(scan.name), claim.project_id)
            if observation_at is not None:
                raise_if_stale_observation(self, claim.project_id, observation_at)
            raise StaleStructureScan("Project identity, scan generation or mtime inputs changed before publication")
        return {"entities": int(rows[0]["entities"]), "edges": int(rows[0]["edges"])}

    def close(self, *, force: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            if self._db is not None:
                if force:
                    try:
                        self._db.client.save()
                    finally:
                        try:
                            self._db.close()
                        finally:
                            self._release_file_lock()
                            self._closed = True
                    return
                self._db.client.save()
                try:
                    self._db.close()
                finally:
                    self._release_file_lock()
                    self._closed = True
                return
            self._release_file_lock()
            self._closed = True


@contextmanager
def open_embedded_snapshot(path: Path, *, read_only: bool) -> Iterator[FalkorLiteRepository]:
    try:
        if not path.is_file():
            raise ValueError("the embedded snapshot must be an existing RDB file")
        if not read_only:
            store = FalkorLiteRepository(path)
            try:
                store.snapshot_store_identity(create=False)
                yield store
            finally:
                store.close(force=True)
            return

        with TemporaryDirectory(prefix="menhir-rdb-") as directory:
            copy = Path(directory) / "snapshot.rdb"
            with FalkorLiteRepository(path).frozen_snapshot_copy(copy):
                store = FalkorLiteRepository(copy)
                try:
                    store.snapshot_store_identity(create=False)
                    yield store
                finally:
                    store.close(force=True)
    except FalkorStoreBusy as error:
        raise ValueError("the embedded graph is in use; stop its runtime before retrying") from error


def initialize_embedded_snapshot(path: Path, *, source: Path | None = None) -> tuple[str, str]:
    """Publish a complete RDB without replacing an existing file."""
    if path.exists():
        raise ValueError("the destination RDB already exists")
    if not path.parent.is_dir():
        raise ValueError("create the destination directory before initializing the RDB")
    with TemporaryDirectory(prefix="menhir-rdb-", dir=path.parent) as directory:
        staged = Path(directory) / "snapshot.rdb"
        if source is not None:
            if not source.is_file():
                raise ValueError("the embedded source must be an existing RDB file")
            with FalkorLiteRepository(source).frozen_snapshot_copy(staged):
                pass
        store = FalkorLiteRepository(staged)
        try:
            identity = store.snapshot_store_identity()
        finally:
            store.close(force=True)
        try:
            path.hardlink_to(staged)
        except FileExistsError:
            raise ValueError("the destination RDB already exists") from None
    return identity


_PROJECT_PARAMETER_TOKENS = re.compile(
    r"'(?:''|\\.|[^'\\])*'|\"(?:\"\"|\\.|[^\"\\])*\"|`(?:``|[^`])*`|//[^\n]*|/\*.*?\*/"
    r"|\$(?P<parameter>[A-Za-z_][A-Za-z0-9_]*)",
    re.DOTALL,
)
_PROJECT_TERMINAL_COUNT = re.compile(r"\bRETURN\s+count\([^)]*\)\s+AS\s+(cnt|deleted|updated)\s*$", re.IGNORECASE)


def _bind_project_parameters(query: str, parameters: dict[str, Any], name: str) -> str:
    """Namespace parameters for the fixed project operation, preserving literals/comments."""

    def replace(match: re.Match[str]) -> str:
        parameter = match.group("parameter")
        if parameter is not None:
            if parameter == "project_now":
                return match.group(0)
            if parameter not in parameters:
                raise ValueError(f"missing structure parameter {parameter}")
            return f"${name}.{parameter}"
        return match.group(0)

    return _PROJECT_PARAMETER_TOKENS.sub(replace, query)


def _project_publication_statement(
    repository: Any,
    claim: Any,
    scan: Any,
    session_id: str,
    user_id: str,
    observation_at: int | None = None,
    attribution: WriteAttribution | None = None,
) -> tuple[str, dict[str, Any]]:
    """Prepare only StructureGraphWriter's project operation, never arbitrary callbacks.

    Mtime reads determine the shared Python incremental/partial policy. Recheck the exact
    inputs in the atomic command. Write results used only for diagnostic counters are
    deferred; batch-edge counts and the exact-one completion assertion execute server-side.
    """
    from menhir.infrastructure.project_identity_binding import root_key_for
    from menhir.infrastructure.structure_queries import StructureGraphWriter
    from menhir.infrastructure.structure_write_fence import (
        _STRUCTURE_NAME_OWNERSHIP_CYPHER,
        _STRUCTURE_OBSERVATION_ORDER_CYPHER,
        _STRUCTURE_PUBLICATION_GUARD_CYPHER,
        record_cypher_for,
    )

    if (
        scan.project_id != claim.project_id
        or scan.identity_generation != claim.generation
        or root_key_for(scan.root_path) != claim.root_key
    ):
        raise ValueError("scan identity disagrees with publication claim")
    if type(scan.scan_generation) is not int or scan.scan_generation < 1:
        raise ValueError("project publication requires a positive scan generation")
    reads: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    paths: set[str] = set()

    class ReadCapture:
        def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            rows = repository.execute(query, params)
            for row in rows:
                if not row.get("path") or row["path"] in paths:
                    raise ValueError("ambiguous structural mtime identity")
                paths.add(row["path"])
            reads.append((query, dict(params), sorted(rows, key=lambda row: (row["path"], row["mtime"]))))
            return rows

    mtimes = StructureGraphWriter(ReadCapture()).get_file_mtimes(scan.name, scan.project_id)
    steps: list[tuple[str, dict[str, Any], str, bool]] = []

    class WriteCapture:
        edge_batch = False

        def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            # Unexpected reads must not be answered with fabricated application state.
            plain = _PROJECT_PARAMETER_TOKENS.sub("", query)
            if not re.search(r"\b(MERGE|CREATE|SET|DELETE|REMOVE)\b", plain):
                raise ValueError("unrecognized project read during write planning")
            match = _PROJECT_TERMINAL_COUNT.search(query.strip())
            alias = match.group(1).lower() if match else "project_rows"
            steps.append((query, dict(params), alias, self.edge_batch))
            return [{"cnt": 0, "deleted": 0, "updated": 1}]

    capture = WriteCapture()

    class Planner(StructureGraphWriter):
        @property
        def _edge_clock_expression(self) -> str:
            return "$project_now"

        def get_file_mtimes(self, project_name: str, project_id: str | None = None) -> dict[str, float]:
            if project_name != scan.name or project_id != scan.project_id:
                raise ValueError("unrecognized project mtime read")
            return dict(mtimes)

        def _stored_scanner_schema(self, project_name: str, project_id: str | None) -> int | None:
            if project_name != scan.name or project_id != scan.project_id:
                raise ValueError("unrecognized project scanner schema read")
            return StructureGraphWriter(repository)._stored_scanner_schema(project_name, project_id)

        def _write_edges_batch(self, *args: Any, **kwargs: Any) -> int:
            capture.edge_batch = True
            try:
                return super()._write_edges_batch(*args, **kwargs)
            finally:
                capture.edge_batch = False

    counts = Planner(capture).write_project(scan, session_id, user_id)
    if not steps or steps[-1][2] != "updated" or any(step[2] == "updated" for step in steps[:-1]):
        raise ValueError("unrecognized project completion contract")
    parameters: dict[str, Any] = {
        "project_id": claim.project_id,
        "project_entities": counts["entities"],
        "project_fixed_edges": counts["edges"],
    }
    parameters["project_now"] = encode_instant(datetime.now(UTC))
    parameters.update({
        "project_id": claim.project_id, "host": claim.host, "root_key": claim.root_key,
        "identity_generation": claim.generation, "scan_generation": scan.scan_generation,
        "observation_at": observation_at,
    })
    parameters["structure_name"] = str(scan.name)
    if attribution is not None:
        parameters.update(attribution.params())
    parts = [
        _STRUCTURE_PUBLICATION_GUARD_CYPHER,
        _STRUCTURE_OBSERVATION_ORDER_CYPHER,
        _STRUCTURE_NAME_OWNERSHIP_CYPHER,
        "WITH p AS identity, true AS gate",
    ]
    for i, (query, params, rows) in enumerate(reads):
        name = f"read{i}"
        parameters[name], parameters[f"snapshot{i}"] = params, rows
        body = _bind_project_parameters(query, params, name)
        parts.append(f"""
CALL {{ WITH gate
    CALL {{ WITH gate WITH gate WHERE gate {body} }}
    WITH path, mtime ORDER BY path, mtime
    RETURN collect({{path:path,mtime:mtime}}) AS actual{i}
}}
WITH identity, gate, actual{i}
WHERE coalesce(actual{i}=$snapshot{i},false)
""")
    # Record the observation only after the mtime snapshot gates: a gate that filters the row
    # returns no rows WITHOUT an error, so nothing earlier rolls back. Every step below either
    # keeps its row or raises, and a raise rolls this SET back with the writes.
    # test_concurrent_observation_order_ends_at_newer_falkor exercises the filtered gate.
    parts.append("WITH identity AS p" + record_cypher_for(attribution))
    parts.append("WITH 0 AS stage_initial")
    previous = "stage_initial"
    edge_counts = ["$project_fixed_edges"]
    for i, (query, params, alias, edge_batch) in enumerate(steps):
        name, result = f"step{i}", f"stage{i}"
        parameters[name] = params
        body = _bind_project_parameters(query, params, name)
        if alias == "project_rows":
            body += " RETURN count(*) AS project_rows"
        parts.append(f"""
CALL {{ WITH {previous}
    CALL {{ WITH {previous} WITH {previous} WHERE {previous}>=0 {body} }}
    RETURN sum({alias}) AS {result}
}}
""")
        if edge_batch:
            edge_counts.append(result)
        previous = result
    parts.append(
        # A zero range step is a native execution error: failed postconditions roll back
        # all preceding writes. The step depends on the actual completion count.
        f"RETURN size(range(0,0,CASE WHEN {previous}=1 THEN 1 ELSE 0 END)) AS committed, "
        f"$project_entities AS entities, toInteger({'+'.join(edge_counts)}) AS edges"
    )
    return "\n".join(parts), parameters
