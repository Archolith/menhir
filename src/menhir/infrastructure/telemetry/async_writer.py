"""Ordered off-loop writer for append-only observability telemetry (#527).

A telemetry write called on an event-loop thread, or on a worker thread a coroutine waits for, is
handed to one FIFO writer thread instead of opening SQLite while the caller waits. Readers drain
the queue first (``McpTelemetryStore._connect``), and erasure drains strictly before it purges, so
neither can miss a write submitted earlier.
A full queue makes the caller write synchronously: back-pressure, never a dropped event.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from menhir.infrastructure.finish_in_thread import loop_caller_waits
from menhir.infrastructure.telemetry.helpers import _utc_now_iso

if TYPE_CHECKING:
    from menhir.infrastructure.telemetry.store import McpTelemetryStore

logger = logging.getLogger(__name__)

_QUEUE_MAX = 10_000
_SHUTDOWN_DRAIN_TIMEOUT_S = 5.0
_MAX_BATCH = 64


@dataclass
class _Completion:
    store: McpTelemetryStore
    fields: dict[str, Any]
    committed: Future[None]

    def __call__(self) -> None:
        _commit([self])


def _commit(batch: list[_Completion]) -> None:
    try:
        batch[0].store._record_batch([item.fields for item in batch])
    except (sqlite3.IntegrityError, sqlite3.ProgrammingError, OverflowError) as error:
        # The failed transaction rolled back. Isolate bad bindings or constraints.
        if len(batch) == 1:
            batch[0].committed.set_exception(error)
        else:
            mid = len(batch) // 2
            _commit(batch[:mid])
            _commit(batch[mid:])
    except Exception as error:  # noqa: BLE001 - forward any error to all waiters without replay
        for item in batch:
            item.committed.set_exception(error)
    else:
        for item in batch:
            item.committed.set_result(None)


class TelemetryDrainTimeout(RuntimeError):
    """Earlier telemetry writes were still queued when a strict drain gave up."""


def event_loop_caller_waits() -> bool:
    """True on an event-loop thread, or on a worker thread that ``finish_in_thread`` waits for."""
    if loop_caller_waits():
        return True
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class TelemetryWriter:
    """One daemon thread applying queued writes in submission order."""

    def __init__(self, maxsize: int = _QUEUE_MAX) -> None:
        self._queue: queue.Queue[tuple[str, Callable[[], object]]] = queue.Queue(maxsize)
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def submit(self, label: str, write: Callable[[], object]) -> bool:
        """Queue ``write``; False when the queue is full and the caller must write itself."""
        self._ensure_thread()
        try:
            self._queue.put_nowait((label, write))
        except queue.Full:
            return False
        return True

    def pending(self) -> int:
        with self._queue.mutex:
            return self._queue.unfinished_tasks

    def is_writer_thread(self) -> bool:
        thread = self._thread
        return thread is not None and threading.current_thread() is thread

    def drain(self, timeout_s: float) -> bool:
        """Wait until every write submitted before this call has been applied.

        Returns False on timeout. Called from the writer thread itself it returns True at once:
        the writer applies items in order, so anything it reads was submitted before the item
        it is running.
        """
        if self.is_writer_thread() or self.pending() == 0:
            return True
        done = threading.Event()
        deadline = time.monotonic() + max(0.0, timeout_s)
        try:
            self._queue.put(("drain-marker", done.set), timeout=max(0.0, timeout_s))
        except queue.Full:
            return False
        self._ensure_thread()
        return done.wait(max(0.0, deadline - time.monotonic()))

    def drain_strict(self, timeout_s: float) -> None:
        if not self.drain(timeout_s):
            raise TelemetryDrainTimeout(
                f"{self.pending()} telemetry write(s) still queued after {timeout_s:.1f}s"
            )

    def _ensure_thread(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        with self._start_lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._run, name="menhir-telemetry-writer", daemon=True
            )
            thread.start()
            self._thread = thread

    def _run(self) -> None:
        carry = None
        while True:
            label, write = carry or self._queue.get()
            carry = None
            consumed = 1
            try:
                if isinstance(write, _Completion):
                    batch = [write]
                    # Coalesce an existing burst without delaying an isolated call.
                    while consumed < _MAX_BATCH:
                        try:
                            following = self._queue.get_nowait()
                        except queue.Empty:
                            break
                        item = following[1]
                        if not isinstance(item, _Completion) or item.store is not write.store:
                            # Preserve this barrier's FIFO position and unfinished-task count.
                            carry = following
                            break
                        batch.append(item)
                        consumed += 1
                    _commit(batch)
                    # Do not keep the last batch alive while waiting for new work.
                    batch.clear()
                    following = item = None
                else:
                    write()
            except Exception as exc:  # noqa: BLE001 - telemetry must never break anything
                logger.warning(
                    "Off-loop telemetry write %s failed (%s): %s", label, type(exc).__name__, exc
                )
            finally:
                del write
                for _ in range(consumed):
                    self._queue.task_done()


TELEMETRY_WRITER = TelemetryWriter()


async def record_completion(store: McpTelemetryStore, **fields: Any) -> None:
    """Wait for commit, retaining the existing contract for custom stores and overload."""
    from menhir.infrastructure.telemetry.store import McpTelemetryStore

    if type(store) is McpTelemetryStore and os.getenv("MENHIR_MCP_GROUP_COMMIT", "0").strip() == "1":
        committed: Future[None] = Future()
        # Cancellation detaches the waiter, never the durable work or its batch peers.
        committed.set_running_or_notify_cancel()
        if TELEMETRY_WRITER.submit("mcp_completion", _Completion(store, fields, committed)):
            await asyncio.wrap_future(committed)
            return
    await asyncio.to_thread(store.record, **fields)


class OffLoopObservabilityWritesMixin:
    """Route append-only observability writes off the event loop.

    Only rows nothing reads back to decide a transition belong here. ``record_memory_revision``,
    ``record_merge`` and ``record_destructive_op`` hold recovery and history data that recall and
    unmerge read, so they stay synchronous. An offloaded bool-returning write reports True
    (accepted); no production caller reads that value.
    """

    def _offloaded(self, label: str, write: Callable[[], object]) -> bool:
        return event_loop_caller_waits() and TELEMETRY_WRITER.submit(label, write)

    def record(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record  # type: ignore[misc]
        if self._offloaded("mcp_event", lambda: parent(*args, **kwargs)):
            return None
        return parent(*args, **kwargs)

    def record_failure(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_failure  # type: ignore[misc]
        if self._offloaded("failure_event", lambda: parent(*args, **kwargs)):
            return True
        return parent(*args, **kwargs)

    def record_episode_task_event(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_episode_task_event  # type: ignore[misc]
        if self._offloaded("episode_task_event", lambda: parent(*args, **kwargs)):
            return None
        return parent(*args, **kwargs)

    def record_lifecycle_event(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_lifecycle_event  # type: ignore[misc]
        if self._offloaded("lifecycle_event", lambda: parent(*args, **kwargs)):
            return None
        return parent(*args, **kwargs)

    def record_lifecycle_action(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_lifecycle_action  # type: ignore[misc]
        if event_loop_caller_waits():
            queued_kwargs = {**kwargs, "recorded_at": kwargs.get("recorded_at") or _utc_now_iso()}
            if TELEMETRY_WRITER.submit("lifecycle_action", lambda: parent(*args, **queued_kwargs)):
                return None
        return parent(*args, **kwargs)

    def record_llm_usage_event(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_llm_usage_event  # type: ignore[misc]
        if self._offloaded("llm_usage_event", lambda: parent(*args, **kwargs)):
            return True
        return parent(*args, **kwargs)

    def record_recall_query(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        parent = super().record_recall_query  # type: ignore[misc]
        if event_loop_caller_waits():
            queued_kwargs = {**kwargs, "created_at": kwargs.get("created_at") or _utc_now_iso()}
            if TELEMETRY_WRITER.submit("recall_query", lambda: parent(*args, **queued_kwargs)):
                return None
        return parent(*args, **kwargs)


def _drain_at_exit() -> None:
    if not TELEMETRY_WRITER.drain(_SHUTDOWN_DRAIN_TIMEOUT_S):
        logger.warning(
            "Exiting with %d telemetry write(s) unapplied", TELEMETRY_WRITER.pending()
        )


atexit.register(_drain_at_exit)


__all__ = [
    "TELEMETRY_WRITER",
    "OffLoopObservabilityWritesMixin",
    "TelemetryDrainTimeout",
    "TelemetryWriter",
    "event_loop_caller_waits",
    "record_completion",
]
