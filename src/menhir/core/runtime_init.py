"""Service initialization, bootstrap, and MCP lifespan.

Part of menhir.core.runtime; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from time import perf_counter
from typing import Any
from menhir.config import MemorySettings
from menhir.core import build_memory_services, prepare_memory_runtime
from menhir.core.bootstrap import build_graph_adapter
from menhir.core.runtime_preflight import collect_runtime_capabilities
from menhir.domain import new_session
from menhir.extensions import RuntimeExtensions, resolve_graph_extensions
from menhir.infrastructure.graph_backend import runtime_graph_backend
from menhir.infrastructure.telemetry import (
    enable_llm_usage_telemetry, enable_operator_warning_persistence, record_lifecycle_event,
)
from .runtime_support import RuntimeContext, _annotate_runtime_failures, _init_lock, _state
from menhir.core.runtime_core import logger, INIT_TIMEOUT
from menhir.core.runtime_saga import (
    SagaRecoveryNotWriteReady, _saga_write_admission_refused, _run_startup_saga_observe, _saga_recovery_is_armed,
)
from menhir.core.runtime_scheduler import (
    _start_scheduler, _run_orphan_recovery_in_background, _run_unmatched_history_clear_in_background,
    _run_self_release_in_background, _run_keyword_warm_in_background,
)
from menhir.core.runtime_shutdown import (
    _cleanup_built_artifacts, _shutdown_runtime, _stop_unmatched_history_clear_task,
    _stop_self_release_task, _stop_keyword_warm_task,
)


def _start_unmatched_history_clear(built: object) -> None:
    """Start the background clear; a failure to start warns and never fails startup."""
    try:
        _state.unmatched_history_clear_task = asyncio.create_task(
            _run_unmatched_history_clear_in_background(built),
            name="menhir-unmatched-history-clear",
        )
    except Exception:
        logger.warning("unmatched history clear did not start", exc_info=True)


def _start_self_release(built: object) -> None:
    """Start the background self release pass; a failure to start warns and never fails startup."""
    try:
        _state.self_release_task = asyncio.create_task(
            _run_self_release_in_background(built),
            name="menhir-self-release",
        )
    except Exception:
        logger.warning("self release pass did not start", exc_info=True)


def _start_keyword_warm(built: object) -> None:
    """Start the keyword statistics warm-up; a failure to start warns and never fails startup."""
    try:
        _state.keyword_warm_task = asyncio.create_task(
            _run_keyword_warm_in_background(built),
            name="menhir-keyword-statistics-warm",
        )
    except Exception as error:
        logger.warning("keyword statistics warm-up did not start (%s)", type(error).__name__)


async def _initialize_services(
    settings: MemorySettings | None = None,
    *,
    candidate_readonly: bool = False,
    extensions: RuntimeExtensions | None = None,
) -> tuple[object, object]:
    # Before anything else. A process that already refused write admission may not rebuild the
    # services that admit writers -- not on a retry, not through a second entry point, not after a
    # shutdown. The refusal outlives every one of those.
    refusal = _saga_write_admission_refused()
    if refusal is not None:
        raise SagaRecoveryNotWriteReady(
            "this process already refused saga write admission and will not initialise again: "
            + refusal
        )

    settings = settings or MemorySettings.from_env()
    extensions = resolve_graph_extensions(extensions)
    writable_maintenance = not candidate_readonly and not settings.benchmark_mode
    if extensions and not writable_maintenance:
        raise ValueError("extensions require a writable maintenance runtime")
    if not candidate_readonly:
        enable_llm_usage_telemetry()
        enable_operator_warning_persistence()

    # The venv-path guard is auto-scoped by preflight (venv_guard_applies): enforced
    # only for a source checkout that carries its own .venv, skipped for pip/pipx/
    # container installs, opt-out via MENHIR_ALLOW_SYSTEM_PYTHON=1. `menhir check`
    # relies on the same default so both commands agree.
    capabilities = await asyncio.to_thread(
        collect_runtime_capabilities,
        settings,
        require_venv=None,
    )
    _state.capabilities = capabilities
    blocking_failures = (
        (not capabilities.venv_ready)
        or (not capabilities.neo4j_ready)
    )
    if blocking_failures:
        annotated_failures = _annotate_runtime_failures(list(capabilities.failures), settings)
        record_lifecycle_event(
            component="runtime_init",
            event="preflight",
            state="failed",
            details={"failures": annotated_failures, "startup_mode": capabilities.startup_mode},
        )
        raise RuntimeError(" | ".join(annotated_failures))
    if extensions and not capabilities.enrichment_ready:
        raise RuntimeError("extensions require maintenance scheduler startup")
    if capabilities.failures:
        record_lifecycle_event(
            component="runtime_init",
            event="preflight",
            state="degraded",
            details={"failures": list(capabilities.failures), "startup_mode": capabilities.startup_mode},
        )

    record_lifecycle_event(component="runtime_init", event="build_memory_services", state="started")
    logger.info("[init 1/5] Building memory services...")
    # Standalone graph surfaces can select a registry while preflight is
    # running. Bind now, after this attempt has passed preflight.
    registry = resolve_graph_extensions(extensions, bind=True)
    if registry is not extensions:
        if not writable_maintenance:
            raise ValueError("extensions require a writable maintenance runtime")
        if not capabilities.enrichment_ready:
            raise RuntimeError("extensions require maintenance scheduler startup")
    partial_resources: dict[str, Any] = {}
    try:
        built = build_memory_services(
            settings,
            capabilities=capabilities,
            read_only=candidate_readonly,
            # Single-process rule: strict only where this same runtime starts the maintenance
            # scheduler (see the scheduler start condition at the end of this function).
            require_scheduler_lease=(
                not candidate_readonly
                and not settings.benchmark_mode
                and capabilities.enrichment_ready
            ),
            _partial_resources=partial_resources,
            preload_rerank=False,
            **({"extensions": registry} if registry else {}),
        )
        # Hashing the ~90 MB model and building the ORT session must not block the event loop.
        from menhir.services.cross_encoder_rerank import preload_for_settings

        await asyncio.to_thread(preload_for_settings, settings)
    except BaseException:
        if partial_resources:
            from types import SimpleNamespace

            await _cleanup_built_artifacts(SimpleNamespace(**partial_resources))
        raise
    try:
        record_lifecycle_event(component="runtime_init", event="build_memory_services", state="completed")
        # No model dir set: fetch the pinned rerank model in the background; recall keeps the RRF
        # floor until it has loaded (services/cross_encoder_rerank.py).
        from menhir.services.cross_encoder_rerank import start_model_fetch

        start_model_fetch(settings, getattr(built, "recall_service", None))

        if candidate_readonly:
            backend = runtime_graph_backend(built)
            if backend is None:
                raise RuntimeError("Candidate-readonly mode requires a graph backend")
            graph_adapter = build_graph_adapter(backend, settings)
            schema_ready = await asyncio.to_thread(graph_adapter.phase_one_schema_ready)
            if not schema_ready:
                from menhir.core.bootstrap import _duplicate_values_suffix

                raise RuntimeError(
                    "candidate-readonly requires the production graph schema to be present; "
                    "schema creation is fenced." + await _duplicate_values_suffix(graph_adapter)
                )
        else:
            record_lifecycle_event(component="runtime_init", event="prepare_memory_runtime", state="started")
            logger.info("[init 3/6] Preparing memory runtime (Graphiti indices + schema)...")
            await prepare_memory_runtime(built)
            record_lifecycle_event(component="runtime_init", event="prepare_memory_runtime", state="completed")

        record_lifecycle_event(component="runtime_init", event="new_session", state="started")
        logger.info("[init 4/6] Creating session...")
        session = new_session("claude-code")
        record_lifecycle_event(
            component="runtime_init",
            event="new_session",
            state="completed",
            details={"session_id": session.session_id},
        )

        # Observe the saga backlog BEFORE any local saga writer can start (CF-20b).
        if not candidate_readonly:
            await _run_startup_saga_observe(built, settings)

        if not candidate_readonly:
            record_lifecycle_event(component="runtime_init", event="resume_pending_episodes", state="started")
            logger.info("[init 5/6] Resuming pending episodes...")
            try:
                await asyncio.wait_for(built.ingest_service.resume_pending_episodes(), timeout=INIT_TIMEOUT)
                record_lifecycle_event(component="runtime_init", event="resume_pending_episodes", state="completed")
            except asyncio.TimeoutError:
                logger.warning("resume_pending_episodes timed out after %ds — continuing (scheduler will retry)", INIT_TIMEOUT)
                record_lifecycle_event(
                    component="runtime_init",
                    event="resume_pending_episodes",
                    state="timeout_skipped",
                    details={"timeout_s": INIT_TIMEOUT},
                )
            except Exception:
                logger.warning("resume_pending_episodes failed during init — continuing", exc_info=True)
                record_lifecycle_event(
                    component="runtime_init",
                    event="resume_pending_episodes",
                    state="error_skipped",
                )

        # Start the in-process maintenance scheduler BEFORE caching `_state.built` / `_state.session`
        # (#1452): if `_start_scheduler` fails or is cancelled, the cleanup block runs and the next
        # `_get_services()` retries init instead of returning a cached runtime with no scheduler.
        if not candidate_readonly and not settings.benchmark_mode and capabilities.enrichment_ready:
            await _start_scheduler(built)

        _state.built = built
        _state.session = session
    except BaseException:
        # Reuse the canonical shutdown order (ingest/recall workers -> Graphiti -> graph backend)
        # so an embedded FalkorDBLite lock/server is never stranded when init fails or cancels.
        if _state.built is not built:
            await _stop_unmatched_history_clear_task()
            await _stop_self_release_task()
            await _stop_keyword_warm_task()
            await _cleanup_built_artifacts(built)
        raise
    # The warm-up only reads, so every mode starts it; shutdown stops it.
    _start_keyword_warm(built)
    if candidate_readonly:
        logger.info(
            "[init done] session=%s, candidate-readonly mutation fence active; "
            "schema, scheduler, enrichment resume, saga recovery, and orphan recovery disabled",
            session.session_id,
        )
        return built, session
    if settings.benchmark_mode:
        # Benchmark isolation: no scheduler (consolidation/decay/structure) and no
        # orphan recovery, so the store is never mutated mid-measurement.
        logger.info(
            "[init done] session=%s, MENHIR_BENCHMARK_MODE=1 — scheduler + orphan recovery disabled",
            session.session_id,
        )
        return built, session
    _state.orphan_recovery_task = asyncio.create_task(
        _run_orphan_recovery_in_background(built, session.session_id),
        name="menhir-orphan-recovery",
    )
    _start_unmatched_history_clear(built)
    _start_self_release(built)
    logger.info(
        "[init done] session=%s, orphan_recovery=background",
        session.session_id,
    )
    return built, session


async def _get_services(
    settings: MemorySettings | None = None,
    *,
    candidate_readonly: bool = False,
    extensions: RuntimeExtensions | None = None,
) -> tuple[object, object]:
    if extensions is None and _state.built is not None and _state.session is not None:
        return _state.built, _state.session

    async with _init_lock:
        registry = resolve_graph_extensions(extensions)
        has_runtime = _state.built is not None and _state.session is not None
        init_task = _state.init_task
        initializing = isinstance(init_task, asyncio.Task) and not init_task.done()
        if has_runtime and not initializing:
            return _state.built, _state.session
        if initializing and extensions and registry is not _state.init_extensions:
            raise ValueError("the runtime is starting with a different extension registry")
        if not initializing:
            init_task = asyncio.create_task(
                _initialize_services(
                    settings, candidate_readonly=candidate_readonly,
                    **({"extensions": registry} if registry else {}),
                )
            )
            _state.init_task = init_task
            _state.init_extensions = registry

    assert isinstance(init_task, asyncio.Task)
    try:
        await asyncio.shield(init_task)
    finally:
        async with _init_lock:
            if _state.init_task is init_task and init_task.done():
                _state.init_task = None
                _state.init_extensions = None
    if _state.built is None or _state.session is None:
        raise RuntimeError("Service initialization completed but built/session is None")
    return _state.built, _state.session


async def _bootstrap_runtime_on_startup() -> None:
    started_at = perf_counter()
    record_lifecycle_event(component="mcp_stdio_boot", event="runtime_bootstrap", state="started")
    logger.info("Starting runtime bootstrap during MCP stdio startup...")
    try:
        await _get_services()
    except asyncio.CancelledError:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="mcp_stdio_boot",
            event="runtime_bootstrap",
            state="cancelled",
            details={"elapsed_ms": elapsed_ms},
        )
        logger.info("Runtime bootstrap during MCP stdio startup was cancelled after %dms", elapsed_ms)
        raise
    except SagaRecoveryNotWriteReady as exc:
        # NOT swallowed like an ordinary bootstrap failure. An ordinary failure leaves a service
        # that cannot serve; this one leaves a backlog whose safety depends on no writer starting.
        # It must reach the lifespan so the process refuses to serve at all.
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="mcp_stdio_boot",
            event="runtime_bootstrap",
            state="refused",
            details={"elapsed_ms": elapsed_ms, "error": str(exc)},
        )
        logger.error(
            "Runtime bootstrap REFUSED saga write admission after %dms: %s", elapsed_ms, exc
        )
        raise
    except Exception as exc:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="mcp_stdio_boot",
            event="runtime_bootstrap",
            state="failed",
            details={"elapsed_ms": elapsed_ms, "error": str(exc)},
        )
        logger.exception("Runtime bootstrap failed during MCP stdio startup after %dms", elapsed_ms)
    else:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="mcp_stdio_boot",
            event="runtime_bootstrap",
            state="completed",
            details={"elapsed_ms": elapsed_ms},
        )
        logger.info("Runtime bootstrap completed during MCP stdio startup in %dms", elapsed_ms)
    finally:
        current = asyncio.current_task()
        if _state.startup_runtime_task is current:
            _state.startup_runtime_task = None


@asynccontextmanager
async def mcp_lifespan(_app: object) -> AsyncIterator[dict[str, object]]:
    startup_task = asyncio.create_task(
        _bootstrap_runtime_on_startup(),
        name="menhir-runtime-startup-bootstrap",
    )
    _state.startup_runtime_task = startup_task
    try:
        # In live mode the bootstrap IS the write-readiness barrier, so it has to finish before
        # anything is served. Backgrounding it and yielding immediately -- correct for observe
        # mode, where the pass is advisory -- turned "refusing startup" into "logging that startup
        # failed while remaining available", which is not a refusal at all.
        if _saga_recovery_is_armed():
            await startup_task
        yield {}
    finally:
        if _state.startup_runtime_task is startup_task:
            _state.startup_runtime_task = None
        if not startup_task.done():
            startup_task.cancel()
            with suppress(asyncio.CancelledError):
                await startup_task
        await _shutdown_runtime()


async def start_runtime(
    settings: MemorySettings | None = None,
    *,
    candidate_readonly: bool = False,
    extensions: RuntimeExtensions | None = None,
) -> RuntimeContext:
    built, session = await _get_services(
        settings, candidate_readonly=candidate_readonly,
        **({"extensions": extensions} if extensions else {}),
    )
    return RuntimeContext(
        built=built,
        session=session,
        scheduler=_state.scheduler,
        capabilities=_state.capabilities,
    )


async def stop_runtime() -> None:
    await _shutdown_runtime()
