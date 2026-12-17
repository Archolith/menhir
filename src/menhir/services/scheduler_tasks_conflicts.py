"""Conflict jobs and failed-enrichment retry.

Part of menhir.services.scheduler_tasks; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from menhir.infrastructure.episode_lifecycle import TRANSIENT_RETRY_CAP, twin_link_completed
from menhir.infrastructure.episode_repository import is_recoverable_context_window_error
from menhir.infrastructure.telemetry import record_failure_event
from menhir.services.enrichment_failures import (
    classify_enrichment_failure, is_session_window_refusal,
)
from menhir.services.scheduler_protocols import (
    SchedulerGraphAdapter, SchedulerIngestService, SchedulerLifecycleService,
)
from menhir.services.scheduler_tasks_core import logger
from menhir.services.scheduler_tasks_queue import _parse_timestamp, compute_failed_retry_delay_s

async def auto_resolve_conflicts(
    lifecycle_service: SchedulerLifecycleService,
    *,
    max_age_days: int = 14,
    limit: int = 50,
) -> dict[str, object]:
    groups_resolved = await asyncio.to_thread(
        lifecycle_service.auto_resolve_stale_conflicts,
        max_age_days=max_age_days,
        limit=limit,
    )
    return {"groups_resolved": groups_resolved}


async def confirm_conflicts(
    lifecycle_service: SchedulerLifecycleService,
    *,
    limit: int = 20,
) -> dict[str, object]:
    counts = await lifecycle_service.confirm_pending_conflicts(limit=limit)
    return dict(counts)


async def review_unresolved_conflicts(
    lifecycle_service: SchedulerLifecycleService,
    *,
    limit: int = 50,
) -> dict[str, object]:
    """Re-evaluate unresolved conflict groups through the LLM reviewer.

    Each unresolved member is re-checked against its group (#654). A member whose
    every pair the LLM rejects leaves the group as false_positive; confirmed members
    stay unresolved for manual attention. This prevents the unresolved queue from growing
    indefinitely with pairs that are merely similar but not contradictory.
    """
    counts = await lifecycle_service.confirm_pending_conflicts(
        limit=limit, status="unresolved", verbose=True,
    )
    logger.info(
        "review_unresolved_conflicts: confirmed=%s cleared=%s errors=%s",
        counts.get("confirmed"), counts.get("cleared"), counts.get("errors"),
    )
    return dict(counts)


async def retry_process_candidate(
    graph_adapter: SchedulerGraphAdapter,
    ingest_service: SchedulerIngestService,
    row: dict,
    max_attempts: int,
    now: datetime,
) -> str:
    """Decide what to do with one failed enrichment candidate. Returns the action taken."""
    episode_uuid = str(row.get("uuid") or "")
    processing_attempts = int(row.get("processing_attempts") or 0)

    # Finalize-from-link: the publish transaction linked q to its twin, so the link (not a name
    # match) says a completion exists. #905: a link to an empty twin whose attempt collapsed (or
    # recorded no outcome) is not a completion; it is classified like any failure below.
    # #906: a completed link is handed to the worker, not finalized here: the requeue below lets
    # the worker's claim return the link, and finalize-from-link runs every post-publish step on the
    # stored text and marks READY under the claim fence. The claim is the FAILED -> ENRICHING
    # transition; it requires FAILED (no live owner), no erase marker and no erased_at, and an
    # attempt left. A completed link skips only the terminal/manual-review gate (the original error
    # no longer applies once the publish is done); the attempt cap, the transient cap and the
    # backoff still bound it, since a transient from-link failure refunds its attempt.
    completed_link = False
    if episode_uuid:
        existing_completion = await asyncio.to_thread(
            graph_adapter.linked_twin_artifact,
            episode_uuid,
        )
        completed_link = existing_completion is not None and twin_link_completed(
            existing_completion
        )

    classification = classify_enrichment_failure(row.get("processing_error"))
    # Only an operator-clearable context-window error (local n_ctx too small) bypasses the
    # terminal gate below and earns the extended retry cap. A hosted provider's hard limit is
    # also a context-window error, but re-sending the same payload cannot ever succeed.
    context_window_mismatch = is_recoverable_context_window_error(row.get("processing_error"))
    session_window_refusal = is_session_window_refusal(row.get("processing_error"))
    error_text = str(row.get("processing_error") or "")
    queue_depth = ingest_service.get_queue_depth()
    context_cap = ingest_service.get_context_window_retry_attempts()
    effective_max = max(max_attempts, context_cap) if context_window_mismatch else max_attempts

    if (
        classification in ("terminal", "manual_review")
        and not context_window_mismatch
        and not completed_link
    ):
        record_failure_event(
            operation="scheduler_retry_failed_enrichments",
            episode_uuid=episode_uuid,
            failure_stage="retry_classification",
            classification=classification,
            retryable=False,
            processing_attempt=processing_attempts,
            queue_depth=queue_depth,
            error_type="terminal_failure" if classification == "terminal" else "manual_review_required",
            error=error_text or classification.replace("_", " "),
            details={"decision": "not_requeued"},
        )
        return "terminal"

    if processing_attempts >= effective_max:
        record_failure_event(
            operation="scheduler_retry_failed_enrichments",
            episode_uuid=episode_uuid,
            failure_stage="retry_attempts_exhausted",
            classification="exhausted",
            retryable=False,
            processing_attempt=processing_attempts,
            queue_depth=queue_depth,
            error_type="retry_attempts_exhausted",
            error=error_text or "retry attempts exhausted",
            details={
                "max_attempts": max_attempts,
                "effective_max": effective_max,
                "decision": "not_requeued",
                "context_window_mismatch": context_window_mismatch,
            },
        )
        return "exhausted"

    # Transient requeues (outage, circuit-open, backpressure) refund `processing_attempts`
    # (#79/#70), so the genuine-failure ceiling above cannot see them. Termination for a
    # permanently dead provider rides this separate, much larger counter instead.
    transient_retries = int(row.get("transient_retries") or 0)
    # Every classification that gets this far is bound by the cap: a completed link and a
    # context-window mismatch skip the terminal gate above, and a transient from-link failure
    # refunds its attempt, so without the cap they requeue and fail forever.
    if transient_retries >= TRANSIENT_RETRY_CAP:
        record_failure_event(
            operation="scheduler_retry_failed_enrichments",
            episode_uuid=episode_uuid,
            failure_stage="retry_transient_exhausted",
            classification="exhausted",
            retryable=False,
            processing_attempt=processing_attempts,
            queue_depth=queue_depth,
            error_type="transient_retries_exhausted",
            error=error_text or "transient retries exhausted",
            details={
                "transient_retries": transient_retries,
                "transient_cap": TRANSIENT_RETRY_CAP,
                "decision": "not_requeued",
            },
        )
        return "exhausted"

    completed_at = _parse_timestamp(row.get("processing_completed_at"))
    retry_delay_s = compute_failed_retry_delay_s(processing_attempts)
    if session_window_refusal:
        # The ordinary backoff starts at 30s. The session window is 900s by default, so without
        # this floor every attempt would land inside the same exhausted window, fail identically,
        # and burn the attempt ceiling -- parking the episode exactly as before while spending
        # calls to get there. Deferring past the window is what makes the retry meaningful.
        retry_delay_s = max(retry_delay_s, int(ingest_service.get_llm_session_window_seconds()))
    if completed_at is not None and (now - completed_at).total_seconds() < retry_delay_s:
        record_failure_event(
            operation="scheduler_retry_failed_enrichments",
            episode_uuid=episode_uuid,
            failure_stage="retry_backoff_wait",
            classification="retryable",
            retryable=True,
            processing_attempt=processing_attempts,
            queue_depth=queue_depth,
            error_type="retry_backoff_wait",
            error=error_text or "retry waiting for backoff",
            details={"retry_delay_s": retry_delay_s, "decision": "deferred"},
        )
        return "waiting"

    if await ingest_service.requeue_failed_episode(episode_uuid):
        return "requeued"
    return "skipped"


async def retry_failed_enrichments(
    ingest_service: SchedulerIngestService,
    graph_adapter: SchedulerGraphAdapter,
    *,
    failed_retry_limit: int = 50,
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    counts: dict[str, int] = dict(requeued=0, terminal=0, waiting=0, exhausted=0, errors=0)
    candidates = await asyncio.to_thread(
        graph_adapter.fetch_failed_episode_retry_candidates, limit=failed_retry_limit
    )
    max_attempts = ingest_service.get_max_enrichment_attempts()
    # Adapters without the method (older fakes) keep the pre-#925 behaviour.
    park = getattr(graph_adapter, "park_failed_episode_retry", None)
    for row in candidates:
        try:
            action = await retry_process_candidate(graph_adapter, ingest_service, row, max_attempts, now)
        except Exception:  # one bad row must not stop the rest of the pass
            logger.warning("Retry candidate %s failed", row.get("uuid"), exc_info=True)
            counts["errors"] += 1
            continue
        if action in counts:
            counts[action] += 1
        # #925: park a row judged not retryable so it stops filling the candidate window and
        # stops writing a failure event every tick. The query re-admits it on a new failure.
        episode_uuid = str(row.get("uuid") or "")
        failed_at = row.get("processing_completed_at")
        if action in ("terminal", "exhausted") and park and episode_uuid and failed_at:
            try:
                await asyncio.to_thread(
                    park, episode_uuid, failed_at=str(failed_at), reason=action
                )
            except Exception:  # bookkeeping only: a failed park must not stop the retry pass
                logger.warning("Could not park retry candidate %s", episode_uuid, exc_info=True)
    return {
        "candidates": len(candidates),
        **counts,
        "queue_depth": ingest_service.get_queue_depth(),
    }
