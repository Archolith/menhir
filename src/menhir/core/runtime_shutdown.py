"""Runtime cleanup and shutdown.

Part of menhir.core.runtime; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from menhir.infrastructure.graph_backend import release_runtime_graph_store, runtime_graph_backend
from menhir.infrastructure.telemetry import record_lifecycle_event
from .runtime_support import _graphiti_search_driver, _state
from menhir.core.runtime_core import logger
from menhir.core.runtime_scheduler import _stop_scheduler
from menhir.services.unmatched_history_clear import STOP_WAIT_S, wait_out


async def _resolve_backend_or_release_store(built: object) -> object | None:
    """Resolve the runtime graph backend, releasing the built store when resolution fails."""
    try:
        return runtime_graph_backend(built)
    except Exception:  # noqa: BLE001 - cleanup must still release the store
        logger.warning("Resolving the graph backend during cleanup failed", exc_info=True)
        try:
            await asyncio.to_thread(release_runtime_graph_store, built)
        except Exception:  # noqa: BLE001 - cleanup must not mask the startup error
            logger.warning("Releasing the graph store during cleanup failed", exc_info=True)
    return None


def _clear_runtime_state() -> None:
    _state.clear_all()


async def _close_keyword_statistics(built: object) -> None:
    """Stop the keyword statistics builds before the drivers close; a failure only warns."""
    try:
        found = _graphiti_search_driver(built)
        close = getattr(found[1], "close_keyword_statistics", None) if found else None
        if close is not None:
            await close()
    except Exception as error:  # noqa: BLE001 - cleanup must still close the drivers
        logger.warning("Closing the keyword statistics failed (%s)", type(error).__name__)


async def _cleanup_built_artifacts(built: object) -> None:
    """Stop workers and release Graphiti + graph backend in canonical shutdown order."""
    if built is None:
        return
    if hasattr(built, "ingest_service"):
        try:
            released = await built.ingest_service.shutdown()
            record_lifecycle_event(
                component="runtime_shutdown",
                event="ingest_service_shutdown",
                state="completed",
                details={"released": released},
            )
        except Exception:
            record_lifecycle_event(
                component="runtime_shutdown",
                event="ingest_service_shutdown",
                state="failed",
            )
            logger.exception("ingest_service shutdown failed")
    if hasattr(built, "recall_service"):
        try:
            await built.recall_service.shutdown()
            record_lifecycle_event(
                component="runtime_shutdown",
                event="recall_service_shutdown",
                state="completed",
            )
        except Exception:
            record_lifecycle_event(
                component="runtime_shutdown",
                event="recall_service_shutdown",
                state="failed",
            )
            logger.exception("recall_service shutdown failed")
    await _close_keyword_statistics(built)
    if hasattr(built, "graphiti_client"):
        try:
            await built.graphiti_client.close()
            record_lifecycle_event(
                component="runtime_shutdown",
                event="graphiti_client_close",
                state="completed",
            )
        except Exception:
            record_lifecycle_event(
                component="runtime_shutdown",
                event="graphiti_client_close",
                state="failed",
            )
            logger.exception("Graphiti client close failed")
    backend = await _resolve_backend_or_release_store(built)
    if backend is not None:
        try:
            await asyncio.to_thread(backend.close)
            record_lifecycle_event(
                component="runtime_shutdown",
                event="neo4j_driver_close",
                state="completed",
            )
        except Exception:
            record_lifecycle_event(
                component="runtime_shutdown",
                event="neo4j_driver_close",
                state="failed",
            )
            logger.exception("Neo4j driver close failed")


async def _stop_unmatched_history_clear_task() -> None:
    """Cancel the background clear and give it a bounded time to stop.

    Cleanup then runs either way. Closing the graph under a stuck read is safe: the clear writes
    nothing once it is stopped, and an embedded graph is only saved by its close.
    """
    task = _state.unmatched_history_clear_task
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        # A little longer than the task's own wait for its worker, so that one normally ends it.
        await wait_out(task, STOP_WAIT_S + 1.0)
    _state.unmatched_history_clear_task = None


async def _stop_self_release_task() -> None:
    """Cancel the background self release pass and give it a bounded time to stop.

    Cleanup then runs either way. Closing the graph under a stuck read is safe: the pass
    writes nothing once it is stopped, and an embedded graph is only saved by its close.
    """
    task = _state.self_release_task
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        # A little longer than the task's own wait for its worker, so that one normally ends it.
        await wait_out(task, STOP_WAIT_S + 1.0)
    _state.self_release_task = None


async def _stop_keyword_warm_task() -> None:
    """Cancel the background keyword statistics warm-up and give it a bounded time to stop."""
    task = _state.keyword_warm_task
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        await wait_out(task, STOP_WAIT_S + 1.0)
    _state.keyword_warm_task = None


async def _shutdown_runtime() -> None:
    built = _state.built
    try:
        orphan_task = _state.orphan_recovery_task
        if isinstance(orphan_task, asyncio.Task) and not orphan_task.done():
            orphan_task.cancel()
            with suppress(asyncio.CancelledError):
                await orphan_task
            _state.orphan_recovery_task = None
        await asyncio.gather(
            _stop_unmatched_history_clear_task(),
            _stop_self_release_task(),
            _stop_keyword_warm_task(),
        )
        await _stop_scheduler()
        await _cleanup_built_artifacts(built)
    finally:
        _clear_runtime_state()


def _schedule_shutdown_runtime(loop: asyncio.AbstractEventLoop) -> None:
    existing = _state.shutdown_task
    if isinstance(existing, asyncio.Task) and not existing.done():
        return
    task = loop.create_task(_shutdown_runtime())
    _state.shutdown_task = task


def _shutdown_runtime_sync() -> None:
    existing_shutdown = _state.shutdown_task
    if isinstance(existing_shutdown, asyncio.Task) and not existing_shutdown.done():
        return
    built = _state.built
    scheduler = _state.scheduler
    if built is None and scheduler is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(_shutdown_runtime())
        except RuntimeError:
            logger.warning("Cannot run async shutdown — no accessible event loop")
            _clear_runtime_state()
    else:
        _schedule_shutdown_runtime(loop)
        logger.debug("Scheduled async shutdown hook on the active event loop")
