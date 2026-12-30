"""Internal FalkorDBLite repository. Native queries only; not a Neo4j compatibility layer.

Instants use Graphiti's UTC ISO string representation, with Python microsecond precision.
Callers bind canonical instants explicitly; execute never translates queries or stored values.
This backend is not yet selectable by production configuration.
Besides the RDB, an owner keeps an append-only write log (see ``falkor_write_log``) so a crash
keeps writes since the last save; a clean close retires it and the RDB alone holds everything.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, RLock
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar
from uuid import uuid4

from menhir.config.graph_backend_config import require_current_falkor_runtime
from menhir.domain.episode_nodes import graphiti_episode_cypher
from menhir.infrastructure import falkor_write_log as _wl
from menhir.infrastructure.falkor_instant import decode_instant, encode_instant  # noqa: F401  (re-exported)
from menhir.infrastructure.graph_telemetry import log_graph_execution
from menhir.infrastructure.neo4j import SagaOwnershipRevoked, _revocation

if TYPE_CHECKING:
    from redis import Redis

    from menhir.infrastructure.project_identity_binding import NestedTarget
    from menhir.infrastructure.structure_publication import SaveStep
    from menhir.infrastructure.structure_write_fence import WriteAttribution

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: FalkorDB applies a write's own timeout only when a server maximum is set, but that maximum also
#: stops statements that pass no timeout (a large erase). So it is about 24 days: no real limit.
SERVER_TIMEOUT_MAX_MS = 2**31 - 1

try:  # POSIX exclusive file locking
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:  # Windows exclusive file locking
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]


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
    namespace_value = (
        f"CASE WHEN {namespace} IS NULL THEN 'N' "
        f"ELSE ('V' + {namespace}) END"
    )
    parts = [
        "'fn1:'", operation, "'\u001f'", kind, "'\u001f'", namespace_value,
    ]
    if subject is not None:
        parts += ["'\u001f'", subject]
    return "(" + " + ".join(parts) + ")"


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

        async def run(self, query: str | list, **kwargs: Any) -> _FalkorQueryResult:
            from graphiti_core.utils.datetime_utils import convert_datetimes_to_strings

            if isinstance(query, list):
                for cypher, params in query:
                    clean = _strip_nul_bytes(convert_datetimes_to_strings(params))
                    await self.graph.query(str(cypher), clean)
                return _FalkorQueryResult([])
            clean = _strip_nul_bytes(convert_datetimes_to_strings(dict(kwargs)))
            result = await self.graph.query(str(query), clean)
            return _FalkorQueryResult(_rows_from_falkor_result(result))

        async def execute_write(self, func: Any, *args: Any, **kwargs: Any) -> Any:
            fence = _extract_publish_fence(args, kwargs)
            if fence is None:
                return await func(self, *args, **kwargs)
            return await _run_composed_publish(self, repo, fence, func, args, kwargs)

    return _SharedFalkorSession


def _clean_params(params: dict[str, object]) -> dict[str, object]:
    """What ``run`` sends for these params: Graphiti's instant strings, no NUL bytes."""
    from graphiti_core.utils.datetime_utils import convert_datetimes_to_strings

    return _strip_nul_bytes(convert_datetimes_to_strings(dict(params)))


async def _run_composed_publish(
    session: object,
    repo: FalkorLiteRepository,
    fence: object,
    func: Callable[..., Awaitable[_T]],
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> _T:
    """A fenced publish as ONE native command (#1483): nothing is written unless all of it is.

    Graphiti's bulk write and the fence hooks run against a ``PublishCapture``; the composed
    command is then dispatched under the namespace lock, which still orders the publish against
    an erase. ``falkor_publish.dispatch_publish`` maps the reply and settles an interrupted
    dispatch. A failed command leaves nothing behind, so no twin cleanup is needed; the startup
    sweep still removes twins that older versions left.
    """
    from menhir.infrastructure.falkor_publish import (
        PublishCapture,
        PublishDispatch,
        dispatch_publish,
    )
    from menhir.infrastructure.publish_fence import PublishFenced, claim_lock_key

    claim = getattr(fence, "claim")
    episode_uuid = _extract_fence_episode_uuid(fence, kwargs) or ""
    namespace_key = await asyncio.to_thread(claim_lock_key, repo, claim, error=PublishFenced)

    async def send(query: str, params: dict[str, object]) -> list[dict[str, object]]:
        return (await session.run(query, **params)).data()  # type: ignore[attr-defined]

    async with repo.fence_locks.hold_async([namespace_key]):
        capture = PublishCapture(repo, _clean_params)
        result = await func(capture, *args, **kwargs)
        await dispatch_publish(
            capture,
            PublishDispatch(
                q_uuid=str(claim.q_uuid),
                episode_uuid=episode_uuid,
                dispatch_id=uuid4().hex,
                send=send,
                settle=repo.execute,
                veto=PublishFenced,
            ),
        )
        return result


_CLEANUP_UNLINKED_TWIN_CYPHER = (
    """
MATCH (q:Episodic {uuid: $q_uuid})
WHERE q.resolved_episode_uuid IS NULL OR q.resolved_episode_uuid <> $episode_uuid
OPTIONAL MATCH (g:Episodic {uuid: $episode_uuid})
WHERE """
    + graphiti_episode_cypher("g")
    + """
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
)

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
    #: Keep an append-only log beside the RDB so a crash loses about the last second of writes
    #: (more if the disk is slow).
    #: False starts none; a log with a marker is still recovered.
    write_log: bool = True
    fence_locks: NamespaceFenceLocks = field(default_factory=NamespaceFenceLocks, init=False, repr=False)
    _db: Any = field(default=None, init=False, repr=False)
    _driver: Any = field(default=None, init=False, repr=False)
    _lock: Any = field(default_factory=RLock, init=False, repr=False)
    _lock_fd: int | None = field(default=None, init=False, repr=False)
    _socket_path: str | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _snapshot_identity_needs_save: bool = field(default=False, init=False, repr=False)
    #: Hash of a private copy's own bytes (RDB plus log) taken before any server opened it.
    #: Set only for a copy made from a source with a marked log; see embedded_snapshot_sha256.
    source_digest: str | None = field(default=None, init=False, repr=False)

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
        _wl.drop_socket_dir(self._socket_path)
        self._socket_path = None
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
                from redis.backoff import ConstantBackoff, NoBackoff
                from redis.retry import Retry
                from redislite.falkordb_client import FalkorDB

                require_current_falkor_runtime()
                self._acquire_file_lock()
                try:
                    # A server left by a dead owner is stopped before any file decision (I4).
                    _wl.stop_leftover(self.path)
                    recover = _wl.prepare_open(self.path)
                    _wl.allow_long_start()
                    # Recorded before the server starts. Given a socket, redislite always starts
                    # its own server and never attaches to one its registry names.
                    self._socket_path = _wl.claim_server(self.path)
                    # redis-py defaults to 5 s, which gives up on a statement the server still runs.
                    # The new server's socket file can exist just before it accepts connections, so
                    # opening retries. Connecting writes nothing; every later command must not retry.
                    # Connecting retries only while the socket is not up. A large file loading is
                    # waited out by the server start timeout (allow_long_start, 300 s).
                    db = FalkorDB(
                        str(self.path),
                        serverconfig=_wl.server_config(self.path, recover=recover),
                        unix_socket_path=self._socket_path,
                        retry=Retry(ConstantBackoff(0.05), 10),
                        socket_timeout=None,
                    )
                    try:
                        db.client.set_retry(Retry(NoBackoff(), 0))
                        self._configure_server(db.client, recover)
                    except BaseException:
                        with contextlib.suppress(Exception):  # keep the first error
                            db.close()
                        raise
                    self._db = db
                except BaseException:
                    self._release_file_lock()
                    raise
            return self._db

    def _configure_server(self, client: Redis, recover: bool) -> None:
        """Server settings, then the write log: used from the log, or built when wanted."""
        client.execute_command("GRAPH.CONFIG", "SET", "TIMEOUT_MAX", SERVER_TIMEOUT_MAX_MS)
        # Before the log is on, so it records each write's results, not query text to run again
        # (randomUUID(), timestamp()).
        client.execute_command("GRAPH.CONFIG", "SET", "EFFECTS_THRESHOLD", 0)
        if recover:
            logger.warning(
                "the write log %s was used to open the store; the .rdb file was not. "
                "A previous Menhir process did not close the store cleanly.",
                _wl.log_path(self.path),
            )
            client.save()  # everything that reads the file (hash, copy) sees the recovered data
            _wl.restore_periodic_saves(client)
        elif self.write_log:
            _wl.start_log(client, self.path)

    @contextmanager
    def frozen_snapshot_copy(self, destination: Path) -> Iterator[None]:
        """Hold the offline source lock for the lifetime of the private copy.

        Copies the write log too when it has a marker. Refuses while a server left by a dead
        owner still runs; it does not stop that server.
        """
        with self._lock:
            if self._db is not None:
                raise RuntimeError("close the embedded graph before copying its snapshot")
            self._acquire_file_lock()
            try:
                if _wl.find_leftover(self.path, settle_s=_wl.SETTLE_WAIT_S) is not None:
                    raise _wl.leftover_alive_error(self.path)
                with_log = _wl.has_marker(self.path)
                if with_log and not self.path.is_file():
                    raise _wl.missing_store_error(self.path)
                if not self.path.is_file():
                    raise ValueError("the embedded snapshot must be an existing RDB file")
                if with_log:
                    _wl.check_log_manifest(self.path)  # before any file is written
                shutil.copyfile(self.path, destination)
                if with_log:  # the log holds writes the RDB does not; the copy needs it too
                    _wl.copy_log(self.path, destination)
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
                    _require_store_file(self.path)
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
                from graphiti_core.driver.falkordb_driver import (
                    FalkorDriver,
                    FalkorDriverSession,
                )
                from redis.asyncio.retry import Retry
                from redis.backoff import NoBackoff

                # The SDK first runs a synchronous INFO probe with the supplied connection
                # options. Install its async retry policy only after that constructor returns.
                client = FalkorDB(unix_socket_path=db.client.socket_file)
                client.connection.set_retry(Retry(NoBackoff(), 0))
                session_cls = _build_shared_falkor_session_class(FalkorDriverSession, self)

                from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations

                class SharedGraphDriver(FalkorDriver):
                    """Menhir tenants are group_id properties within the owned graph."""

                    _menhir_search_ops: MenhirSearchOperations | None = None

                    @property
                    def search_ops(self) -> MenhirSearchOperations:
                        # One instance for the driver's life: it owns the vector-index catalog and
                        # the keyword limiter every search shares. ``clone`` returns self.
                        ops = self._menhir_search_ops
                        if ops is None:
                            ops = self._menhir_search_ops = MenhirSearchOperations()
                        return ops

                    def clone(self, database: str) -> Any:
                        # Graphiti requests a database clone for each logical group. Menhir's
                        # direct repositories and policy joins must see those same records.
                        return self

                    def session(self, database: str | None = None) -> Any:
                        graph_name = database or self._database
                        return session_cls(self.client.select_graph(graph_name))

                self._driver = SharedGraphDriver(falkor_db=client, database=self.database)
            return self._driver

    async def graphiti_schema_settled(self) -> None:
        """Wait for the index build Graphiti's driver starts when it is created.

        ``core/bootstrap.py`` calls this when Graphiti's client failed to build: the driver can
        still be sending index commands, and startup must not go on while it does. The publish
        path no longer waits. Its errors are Graphiti's to report; this only orders startup after it.
        """
        task = getattr(self._driver, "_init_task", None)
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            return
        with contextlib.suppress(Exception):
            await asyncio.shield(task)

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
        # A write queued behind a long one can use up its limit while waiting; accepted
        # because a stopped write is undone in full and its caller retries.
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
        step: SaveStep | None = None,
        nested_targets: dict[str, NestedTarget] | None = None,
    ) -> dict[str, int]:
        """Publish a scan, or one *step* of a folder-by-folder save, in one guarded native command."""
        from menhir.infrastructure.falkor_structure_publication import project_publication_plan
        from menhir.infrastructure.structure_write_fence import (
            StaleStructureScan,
            StructureNameOwned,
            _name_owner_message,
            raise_if_stale_observation,
            raise_if_structure_renamed,
            structure_name_owners,
        )

        publication = project_publication_plan(
            self, claim, scan, session_id, user_id, observation_at=observation_at,
            attribution=attribution, step=step, nested_targets=nested_targets,
        )
        query, params = publication.plan.compose()
        outcome = publication.plan.interpret(self.execute(query, params))
        if not outcome.committed:
            owners = structure_name_owners(self, str(scan.name), claim.project_id)
            if owners:
                raise StructureNameOwned(
                    _name_owner_message(str(scan.name), claim.project_id, owners)
                )
            raise_if_structure_renamed(self, str(scan.name), claim.project_id)
            if observation_at is not None:
                raise_if_stale_observation(self, claim.project_id, observation_at)
            raise StaleStructureScan("Project identity, scan generation or mtime inputs changed before publication")
        return {"entities": publication.entities, "edges": publication.edges(outcome)}

    def _disconnect_other_clients(self) -> None:
        """Drop every other connection so redislite really stops the server on close.

        The file lock means every other connection is this process's own.
        """
        try:
            self._db.client.client_kill_filter(_type="normal", skipme=True)
        except Exception:
            logger.warning("could not disconnect other Falkor clients before close", exc_info=True)

    def _close_with_log(self, force: bool) -> None:
        """Final save, SHUTDOWN SAVE, then retire the log only if the save is proven on disk."""
        client = self._db.client
        previous: str | None = None
        try:
            previous = _wl.periodic_save_off(client)  # nothing else may rewrite the RDB now
            client.save()
            before = _wl.file_signature(self.path)
        except BaseException:
            if not force:
                if previous is not None:
                    _wl.periodic_save_restore(client, previous)  # still open and usable
                raise
            with contextlib.suppress(Exception):  # keep the first error
                self._shutdown_and_release(client, None)
            raise
        self._shutdown_and_release(client, before)

    def _shutdown_and_release(self, client: Redis, before: tuple[int, int, int] | None) -> None:
        db = self._db
        redis_dir, registry = db.client.redis_dir, db.client.settingregistryfile
        try:
            self._disconnect_other_clients()
            saved = False
            if before is not None:
                saved = _wl.shutdown_saved(client)
                _wl.retire_after_shutdown(self.path, before, saved)
            else:
                logger.warning("keeping the write log %s: the final save failed", _wl.log_path(self.path))
            db.close()
            _wl.finish_redislite_cleanup(client, redis_dir, registry)
        finally:
            self._release_file_lock()
            self._closed = True

    def close(self, *, force: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            if self._db is not None:
                if _wl.has_log(self.path):
                    self._close_with_log(force)
                    return
                # The final save and shutdown have no time limit on purpose; stopping the save
                # would lose data.
                if force:
                    try:
                        self._db.client.save()
                    finally:
                        try:
                            self._disconnect_other_clients()
                            self._db.close()
                        finally:
                            self._release_file_lock()
                            self._closed = True
                    return
                self._db.client.save()
                try:
                    self._disconnect_other_clients()
                    self._db.close()
                finally:
                    self._release_file_lock()
                    self._closed = True
                return
            self._release_file_lock()
            self._closed = True


def _require_store_file(path: Path) -> None:
    if path.is_file():
        return
    if _wl.has_marker(path):
        raise _wl.missing_store_error(path)
    raise ValueError("the embedded snapshot must be an existing RDB file")


@contextmanager
def open_embedded_snapshot(path: Path, *, read_only: bool) -> Iterator[FalkorLiteRepository]:
    try:
        _require_store_file(path)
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
                # Taken from the copy's bytes before a server opens it: opening recovers the log and
                # re-saves the RDB, whose bytes then differ from run to run (creation time).
                digest = _wl.log_content_sha256(copy) if _wl.has_marker(copy) else None
                store = FalkorLiteRepository(copy, write_log=False)  # a private read-only copy
                store.source_digest = digest
                try:
                    store.snapshot_store_identity(create=False)
                    yield store
                finally:
                    store.close(force=True)
    except FalkorStoreBusy as error:
        raise ValueError("the embedded graph is in use; stop its runtime before retrying") from error


def _refuse_old_store_files(path: Path) -> None:
    """An old store's log or server at *path* would replace the RDB published there."""
    if _wl.has_log(path):
        raise ValueError(f"remove the old write log {_wl.log_path(path)} before creating {path}")
    if _wl.find_leftover(path) is not None:
        raise _wl.leftover_alive_error(path)


def initialize_embedded_snapshot(path: Path, *, source: Path | None = None) -> tuple[str, str]:
    """Publish a complete RDB without replacing an existing file."""
    if path.exists():
        raise ValueError("the destination RDB already exists")
    _refuse_old_store_files(path)
    if not path.parent.is_dir():
        raise ValueError("create the destination directory before initializing the RDB")
    with TemporaryDirectory(prefix="menhir-rdb-", dir=path.parent) as directory:
        staged = Path(directory) / "snapshot.rdb"
        if source is not None:
            if not source.is_file() and not _wl.has_marker(source):
                raise ValueError("the embedded source must be an existing RDB file")
            with FalkorLiteRepository(source).frozen_snapshot_copy(staged):
                pass
        store = FalkorLiteRepository(staged, write_log=False)
        try:
            identity = store.snapshot_store_identity()
        finally:
            store.close(force=True)
        if _wl.has_log(staged):
            # The final save could not be confirmed, so the RDB may be incomplete.
            raise OSError(
                f"the staged store kept its write log {_wl.log_path(staged)}; "
                "the RDB was not published because it may be incomplete"
            )
        _refuse_old_store_files(path)
        try:
            path.hardlink_to(staged)
        except FileExistsError:
            raise ValueError("the destination RDB already exists") from None
    return identity
