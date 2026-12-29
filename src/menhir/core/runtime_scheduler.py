"""Maintenance scheduler start/stop and orphan recovery.

Part of menhir.core.runtime; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import suppress
from functools import partial
from time import perf_counter
from menhir.infrastructure.graph_backend import runtime_graph_backend
from menhir.infrastructure.telemetry import default_telemetry_db_path, record_lifecycle_event
from menhir.infrastructure.view_embedder import make_view_embedder, view_embedder_version
from menhir.services import MaintenanceScheduler
from menhir.services.embedding_identity import embedder_model_name
from menhir.services.unmatched_history_clear import run_unmatched_history_clear_async
from menhir.services.erasure_self_release import run_self_release_pass_async
from .runtime_support import _graphiti_search_driver, _state
from menhir.core.runtime_core import logger
from menhir.core.runtime_saga import _record_projection_report
from menhir.core.runtime_startup import _run_initial_structure_scan, _run_startup_artifact_reconcile

async def _start_scheduler(built: object) -> MaintenanceScheduler:
    existing = _state.scheduler
    if isinstance(existing, MaintenanceScheduler):
        await existing.start()
        setattr(built, "scheduler", existing)
        return existing

    settings = getattr(built, "settings", None)
    projection_workers = ()
    projection_retained = ()
    registrations = getattr(built, "projection_registrations", ())
    backend = runtime_graph_backend(built)
    if registrations:
        from menhir.services.projection_reconciliation import ProjectionReconciler

        from menhir.services.projection_upgrade import (
            RUNNING,
            RetainedWorkResolver,
            publish_projection_definitions,
        )

        if backend is None:
            raise RuntimeError('projection registrations require a graph backend')
        queue = backend.scheduler_projection_lifecycle()
        # Publish each extension's definition before any lane starts (#725). Lanes read only
        # work at the shared-current version, so the retained-work policy need not finish
        # first: each lane runs it as a background job (#1145), recording progress (#1154).
        reports = await asyncio.to_thread(publish_projection_definitions, queue, registrations)
        record = partial(_record_projection_report, queue, socket.gethostname())
        for report in reports:
            await asyncio.to_thread(record, report)
        by_id = {item.definition.definition_id: item for item in registrations}
        projection_retained = tuple(
            RetainedWorkResolver(queue, by_id[report.definition_id], published=report, on_progress=record)
            for report in reports
            if report.state == RUNNING
        )
        projection_workers = tuple(
            ProjectionReconciler(queue, item.definition, materializer=item.materializer)
            for item in registrations
        )
    verifier_sync_enabled = getattr(settings, "verifier_sync_enabled", False)
    verifier_repo = None
    verifier_context = None
    if verifier_sync_enabled and backend is not None:
        from menhir.services.verifier_sync import VerifierContext, seed_default_verifiers

        try:
            verifier_repo = backend.verifiers()
            verifier_context = VerifierContext(settings=settings)
        except Exception:
            logger.exception("Verifier repository unavailable; verifier sync job disabled")
            verifier_sync_enabled = False
            verifier_repo = None
            verifier_context = None
        else:
            try:
                await asyncio.to_thread(seed_default_verifiers, verifier_repo)
            except Exception:
                logger.exception("Verifier seeding failed; sync job will run against existing verifiers")

    # Toggle the (behavior-neutral) audit trails from settings. Global switches, so they are set once
    # here rather than threaded through the scheduler / recall service.
    from menhir.infrastructure import consolidation_audit
    from menhir.infrastructure.audit_trail import RECALL as _recall_audit

    consolidation_audit.set_enabled(
        getattr(settings, "personal_memory_consolidation_audit_enabled", False)
    )
    _recall_audit.set_enabled(
        getattr(settings, "personal_memory_recall_audit_enabled", False)
    )

    scalar_state_enabled = getattr(settings, "personal_memory_scalar_state_enabled", False)
    counting_enabled = getattr(settings, "personal_memory_counting_enabled", False)
    if counting_enabled and not scalar_state_enabled:
        logger.warning(
            "personal-memory counting enabled but scalar state is disabled; "
            "counting needs scalar state and will do nothing")
    from menhir.infrastructure.graphiti_client import sync_client_breakers

    chat_breaker, embed_breaker = sync_client_breakers(
        getattr(built, "graphiti_client", None), settings)
    personal_memory_llm = None
    if (scalar_state_enabled or counting_enabled) and settings is not None:
        from menhir.config.settings_model import parse_extra_body
        from menhir.infrastructure.sync_llm import make_sync_chat

        pm_model = getattr(settings, "personal_memory_consolidation_chat_model", "") or None
        pm_extra_body = parse_extra_body(
            getattr(settings, "personal_memory_consolidation_chat_extra_body", "") or "",
            env_name="MENHIR_PERSONAL_MEMORY_CHAT_EXTRA_BODY")
        pm_timeout_s = float(getattr(settings, "personal_memory_consolidation_chat_timeout_s", 0) or 0)
        personal_memory_llm = make_sync_chat(
            settings, model=pm_model,
            max_tokens=getattr(settings, "personal_memory_consolidation_max_tokens", 8192),
            disable_reasoning=bool(getattr(
                settings, "personal_memory_consolidation_disable_reasoning", False)),
            **({"extra_body": pm_extra_body} if pm_extra_body else {}),
            **({"timeout_s": pm_timeout_s} if pm_timeout_s > 0 else {}),
            **({"breaker": chat_breaker} if chat_breaker is not None else {}))
        if personal_memory_llm is None:
            logger.warning(
                "personal-memory consolidation or scalar state enabled but no sync chat provider; job disabled")

    scheduler = MaintenanceScheduler(
        ingest_service=built.ingest_service,
        graph_adapter=built.graph_adapter,
        lifecycle_service=getattr(built, "lifecycle_service", None),
        candidate_service=getattr(built, "candidate_service", None),
        projection_workers=projection_workers,
        projection_retained=projection_retained,
        revision_retention_days=getattr(settings, "revision_retention_days", 14),
        # CF-171: thread the windows through. The finding this fixes is a sibling of CF-166 --
        # a retention control that existed and was never called -- so leaving these parsed but
        # unread would reproduce the exact defect.
        telemetry_observability_retention_days=getattr(
            settings, "telemetry_observability_retention_days", 30
        ),
        telemetry_diagnostic_retention_days=getattr(
            settings, "telemetry_diagnostic_retention_days", 90
        ),
        structure_watcher_interval_s=getattr(settings, "structure_watcher_interval_s", 1800.0),
        structure_watcher_enabled=getattr(settings, "structure_watcher_enabled", True),
        structure_fill_enabled=getattr(settings, "structure_fill_enabled", True),
        experience_counter_enabled=getattr(settings, "experience_counter_enabled", True),
        experience_embed=(
            make_view_embedder(
                settings, **({"breaker": embed_breaker} if embed_breaker is not None else {}))
            if settings is not None else None
        ),
        experience_embed_version=view_embedder_version(settings) if settings is not None else None,
        # Same embedder and model stamp as the ingest-time step (enrichment_steps.embed_episode_content).
        source_embedding_embed=getattr(getattr(built, "graphiti_client", None), "embed_query", None),
        source_embedding_model_name=(
            (lambda: embedder_model_name(built.graphiti_client))
            if getattr(built, "graphiti_client", None) is not None else None
        ),
        verifier_sync_enabled=verifier_sync_enabled,
        verifier_sync_interval_s=getattr(settings, "verifier_sync_interval_s", 300.0),
        verifier_repo=verifier_repo,
        verifier_context=verifier_context,
        counting_enabled=counting_enabled,
        counting_perceiver_version=getattr(
            settings, "personal_memory_counting_perceiver_version", "v1"),
        counting_lease_seconds=getattr(
            settings, "personal_memory_counting_lease_seconds", 900),
        personal_memory_interval_s=getattr(settings, "personal_memory_consolidation_interval_s", 300.0),
        personal_memory_llm=personal_memory_llm,
        personal_memory_k=getattr(settings, "personal_memory_consolidation_k", 3),
        personal_memory_call_budget=getattr(settings, "personal_memory_consolidation_call_budget", 300),
        scalar_state_enabled=scalar_state_enabled,
        scalar_state_perceiver_version=getattr(
            settings, "personal_memory_scalar_state_perceiver_version", "v2"),
        scalar_threshold=getattr(settings, "personal_memory_scalar_threshold", 1.0),
        scalar_history_enabled=getattr(settings, "personal_memory_scalar_history_enabled", False),
        scalar_approximate_enabled=bool(
            getattr(settings, "personal_memory_scalar_approximate_enabled", True)),
        scalar_evaluation_receipts_enabled=bool(getattr(
            settings, "personal_memory_scalar_evaluation_receipts_enabled", False)),
    )
    startup_tasks: list[asyncio.Task[object]] = []
    try:
        await scheduler.start()
        snapshot = scheduler.status_snapshot()
        if not snapshot.get("maintenance_running", snapshot.get("running")):
            lease = snapshot.get("lease") or {}
            logger.warning(
                "Maintenance scheduler not started in this process; blocked_reason=%s "
                "active_owner_pid=%s standby=%s",
                lease.get("blocked_reason"),
                (lease.get("active_owner") or {}).get("owner_pid"),
                lease.get("standby"),
            )
        elif getattr(settings, "structure_watcher_enabled", True):
            startup_tasks.append(
                asyncio.create_task(
                    _run_initial_structure_scan(scheduler),
                    name="menhir-initial-structure-scan",
                )
            )
        if getattr(settings, "artifact_reconcile_mode", "audit") != "off":
            startup_tasks.append(
                asyncio.create_task(
                    _run_startup_artifact_reconcile(built, settings),
                    name="menhir-startup-artifact-reconcile",
                )
            )
        _state.scheduler = scheduler
        setattr(built, "scheduler", scheduler)
    except BaseException:
        for task in startup_tasks:
            task.cancel()
        if _state.scheduler is scheduler:
            _state.scheduler = None
        with suppress(Exception):
            await scheduler.stop()
        raise
    return scheduler


async def _stop_scheduler() -> None:
    scheduler = _state.scheduler
    if isinstance(scheduler, MaintenanceScheduler):
        try:
            await scheduler.stop()
        except asyncio.CancelledError:
            logger.debug("Maintenance scheduler task was already cancelled during runtime shutdown")
        finally:
            _state.scheduler = None


async def _run_orphan_recovery_in_background(built: object, session_id: str) -> None:
    started_at = perf_counter()
    record_lifecycle_event(component="runtime_init", event="recover_orphans", state="started")
    logger.info("[post-init] Recovering orphans in background...")
    try:
        orphan_result = await built.lifecycle_service.recover_orphans()
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="runtime_init",
            event="recover_orphans",
            state="completed",
            details={
                "elapsed_ms": elapsed_ms,
                "promoted": getattr(orphan_result, "promoted", None),
                "deleted": getattr(orphan_result, "deleted", None),
                "session_id": session_id,
            },
        )
        logger.info(
            "[post-init done] session=%s, orphans_promoted=%d orphans_deleted=%d",
            session_id,
            getattr(orphan_result, "promoted", -1),
            getattr(orphan_result, "deleted", -1),
        )
    except asyncio.CancelledError:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        record_lifecycle_event(
            component="runtime_shutdown",
            event="recover_orphans",
            state="cancelled",
            details={"elapsed_ms": elapsed_ms, "session_id": session_id},
        )
        raise
    except Exception:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        logger.warning("recover_orphans failed in background — skipping", exc_info=True)
        record_lifecycle_event(
            component="runtime_init",
            event="recover_orphans",
            state="error_skipped",
            details={"elapsed_ms": elapsed_ms, "session_id": session_id},
        )
    finally:
        current = asyncio.current_task()
        if _state.orphan_recovery_task is current:
            _state.orphan_recovery_task = None


async def _run_unmatched_history_clear_in_background(built: object) -> None:
    started_at = perf_counter()
    try:
        status = await run_unmatched_history_clear_async(
            built.graph_adapter, default_telemetry_db_path()
        )
        logger.info(
            "[post-init done] unmatched_history_clear=%s elapsed_ms=%d",
            status,
            int((perf_counter() - started_at) * 1000),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("unmatched history clear failed in background — skipping", exc_info=True)
    finally:
        current = asyncio.current_task()
        if _state.unmatched_history_clear_task is current:
            _state.unmatched_history_clear_task = None


async def _run_keyword_warm_in_background(built: object) -> None:
    """Count the whole database's words once, so the first keyword search need not wait for it."""
    started_at = perf_counter()
    try:
        found = _graphiti_search_driver(built)
        warm = getattr(found[1], "warm_keyword_statistics", None) if found else None
        if warm is None:
            return
        await warm(found[0])
        logger.info(
            "[post-init done] keyword_statistics elapsed_ms=%d",
            int((perf_counter() - started_at) * 1000),
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "keyword statistics warm-up failed in background (%s); skipping",
            type(error).__name__,
        )
    finally:
        current = asyncio.current_task()
        if _state.keyword_warm_task is current:
            _state.keyword_warm_task = None


async def _run_self_release_in_background(built: object) -> None:
    started_at = perf_counter()
    try:
        released = await run_self_release_pass_async(
            built.graph_adapter, default_telemetry_db_path()
        )
        logger.info(
            "[post-init done] self_release=%d elapsed_ms=%d",
            released,
            int((perf_counter() - started_at) * 1000),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("self release pass failed in background — skipping", exc_info=True)
    finally:
        current = asyncio.current_task()
        if _state.self_release_task is current:
            _state.self_release_task = None
