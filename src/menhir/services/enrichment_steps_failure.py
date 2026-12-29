"""Pipeline step 5 failure handling and the timeout-bounded add_episode dual-path helper.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import traceback
from datetime import datetime
from time import perf_counter
from typing import (
    Any,
    Callable,
)

from menhir.domain.self_identity import (
    SelfEvidenceKind,
    SelfIdentityContext,
    SelfSubjectEndpointEnvelope,
)
from menhir.infrastructure.self_binding import (
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
)
from menhir.infrastructure import GraphitiClient
from menhir.infrastructure.episode_failure_text import FailureTextGuard
from menhir.infrastructure.finish_in_thread import finish_in_thread
from menhir.infrastructure.graphiti_candidate_capture import active_candidate_capture
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    active_request_log,
    capture_graphiti_requests,
)
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    GateFence,
    MenhirPublishFence,
)
from menhir.infrastructure.telemetry import (
    record_failure_event,
    record_lifecycle_event,
    record_mcp_event,
)
from menhir.infrastructure.openai_rate_limit import (
    await_with_backoff_aware_timeout,
    quota_exhausted_error,
)
from menhir.infrastructure.graphiti_extraction_policy import (
    begin_extraction_receipt,
    clear_extraction_receipt,
)
from menhir.services.enrichment_failures import (
    classify_enrichment_failure,
    content_free_failure_text,
    is_graphiti_output_parse_error,
    persisted_failure_text,
)
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
)
from menhir.services.enrichment_steps_finalize import _coverage_receipt
from menhir.services.enrichment_steps_helpers import (
    claimed_namespace,
    failure_details_from_exception,
    link_extraction_outcome,
)


# ---------------------------------------------------------------------------
# Pipeline step 5 — handle enrichment failure
# ---------------------------------------------------------------------------

async def handle_enrichment_failure(
    ctx: EnrichmentContext,
    exc: BaseException,
) -> None:
    """Classify and emit events for enrichment failures.

    Note: the caller is responsible for incrementing ``_failed_enrichments``
    *before* calling this function.
    """

    duration_ms = int((perf_counter() - ctx.started) * 1000)
    # A Graphiti-wrapped billing refusal (402 or insufficient_quota 429) reads as a generic error; record the real cause.
    exc = quota_exhausted_error(exc) or exc
    error_type = type(exc).__name__
    classification = classify_enrichment_failure(exc, error_type=error_type)
    text = persisted_failure_text(exc)
    # A shutdown cancel during the write must not lose the report of a failure that was recorded.
    failed, cancelled = await finish_in_thread(
        ctx.graph_adapter.mark_episode_failed,
        ctx.episode_uuid,
        text,
        worker_id=ctx.worker_id,
        transient_requeue=classification == "retryable",
        claim_started_at=ctx.claimed.get("processing_started_at"),
        coverage=_coverage_receipt(
            ctx,
            outcome="failed",
            reason=error_type,
        ),
        text_guard=FailureTextGuard(
            reduced=content_free_failure_text(text),
            namespace_key=ctx.claim_fence.namespace_key if ctx.claim_fence else None,
            epoch=ctx.failure_text_epoch,
        ),
    )
    if not failed:
        logger.info(
            "Skipping failed finalization after ownership lost episode_id=%s worker=%s error=%s",
            ctx.episode_uuid,
            ctx.worker_id,
            error_type,
        )
    else:
        _report_enrichment_failure(
            ctx, exc, error_type=error_type, classification=classification, duration_ms=duration_ms
        )
    if cancelled is not None:
        raise cancelled


def _report_enrichment_failure(
    ctx: EnrichmentContext,
    exc: BaseException,
    *,
    error_type: str,
    classification: str,
    duration_ms: int,
) -> None:
    """Emit the lifecycle, MCP and failure events of a failure the graph has recorded."""
    failure_stage = (
        "graphiti_invalid_output"
        if is_graphiti_output_parse_error(exc, error_type=error_type)
        else "graphiti_exception"
    )
    failure_details = {
        "source": ctx.claimed.get("source"),
        "session_id": ctx.claimed.get("session_id"),
        "user_id": ctx.claimed.get("user_id"),
        "duration_ms": duration_ms,
    }
    failure_details.update(failure_details_from_exception(exc))
    record_lifecycle_event(
        component="ingest_worker",
        event="episode_failed",
        state="failed",
        episode_uuid=ctx.episode_uuid,
        details={"error_type": type(exc).__name__},
    )
    record_mcp_event(
        namespace=claimed_namespace(ctx),
        kind="background",
        operation="episode_enrichment",
        payload={
            "episode_uuid": ctx.episode_uuid,
            "processing_attempts": ctx.processing_attempts,
            "queue_depth": ctx.get_queue_depth(),
        },
        duration_ms=duration_ms,
        success=False,
        error=str(exc),
    )
    record_failure_event(
        operation="episode_enrichment",
        episode_uuid=ctx.episode_uuid,
        failure_stage=failure_stage,
        classification=classification,
        retryable=classification == "retryable",
        processing_attempt=ctx.processing_attempts,
        queue_depth=ctx.get_queue_depth(),
        worker_id=ctx.worker_id,
        error_type=error_type,
        error=str(exc),
        traceback_text="".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ),
        details=failure_details,
        namespace=ctx.claim_fence.namespace_key if ctx.claim_fence else None,
        gate_epoch=ctx.failure_text_epoch,
    )
    logger.error("Background enrichment failed episode_id=%s error=%s", ctx.episode_uuid, error_type)

# ---------------------------------------------------------------------------
# Dual-path helper — timeout-bounded Graphiti add_episode
# ---------------------------------------------------------------------------

async def add_episode_with_timeout(
    graphiti_client: GraphitiClient,
    *,
    name: str,
    episode_body: str,
    source_description: str,
    reference_time: datetime,
    episode_uuid: str | None = None,
    attempt: int = 1,
    timeout_s: float = 300.0,
    group_id: str = "",
    relationless_repair_context_loader: Callable[[], tuple[str, ...]] | None = None,
    self_identity: SelfIdentityContext | None = None,
    self_subject_endpoint: SelfSubjectEndpointEnvelope | None = None,
    self_bind_mode: SelfBindMode = SelfBindMode.OFF,
    turn_role: str = "unknown",
    inferred_subject_endpoint: Any | None = None,
    inferred_bind_mode: SelfBindMode = SelfBindMode.OFF,
    claim_fence: ClaimFence | None = None,
    gate_fence: GateFence | None = None,
) -> Any:
    """Bound one Graphiti add_episode call so stuck requests fail back into retry flow.

    Takes explicit params (not ctx) because the legacy ``ingest_episode()``
    path also calls this function.

    ``self_identity`` carries the LOGICAL namespace and the trusted author evidence, separately
    from ``group_id``, which is the physical Graphiti partition. Logical ``default`` maps to
    physical ``""``, so identity must never be inferred from ``group_id``. Callers that cannot
    prove an author omit it and no self binding occurs.
    """

    receipt_episode_key = str(episode_uuid or "").strip()
    if self_subject_endpoint is not None:
        if self_bind_mode is not SelfBindMode.ENFORCE:
            raise InvalidSelfSubjectDeclarationError(
                "a self-subject endpoint may be dispatched only in enforce mode"
            )
        if not receipt_episode_key or self_subject_endpoint.episode_uuid != receipt_episode_key:
            raise InvalidSelfSubjectDeclarationError(
                "self-subject endpoint does not belong to the active pending episode"
            )
        if self_identity is None or self_subject_endpoint.namespace != self_identity.namespace:
            raise InvalidSelfSubjectDeclarationError(
                "self-subject endpoint namespace does not match its identity context"
            )
        if self_subject_endpoint.turn_evidence_uuid != str(
            self_identity.turn_evidence_uuid or ""
        ).strip():
            raise InvalidSelfSubjectDeclarationError(
                "self-subject endpoint turn does not match its identity context"
            )
    if inferred_subject_endpoint is not None and (
        not receipt_episode_key
        or inferred_subject_endpoint.episode_uuid != receipt_episode_key
        or (
            self_identity is not None
            and inferred_subject_endpoint.namespace != self_identity.namespace
        )
    ):
        raise InvalidSelfSubjectDeclarationError(
            "inferred endpoint scope does not match its extraction"
        )
    if (
        self_identity is not None
        and self_identity.evidence_kind is SelfEvidenceKind.EXPLICIT_SELF_SUBJECT
    ):
        # ``name`` is a display/reconciliation anchor, not an episode identifier. Allowing it to
        # stand in here lets a declaration scoped to one pending episode authorize an unrelated
        # Graphiti request that happens to reuse the same name. A structured declaration therefore
        # requires the external pending-episode UUID that owns this exact extraction invocation.
        if not receipt_episode_key:
            raise InvalidSelfSubjectDeclarationError(
                "an exact self-subject declaration requires the pending episode UUID; "
                "the episode name is not identity scope"
            )
        if str(self_identity.episode_uuid or "").strip() != receipt_episode_key:
            raise InvalidSelfSubjectDeclarationError(
                f"declared self subject belongs to episode {self_identity.episode_uuid!r}, not "
                f"pending episode {episode_uuid!r}; refusing Graphiti dispatch"
            )

    record_lifecycle_event(
        component="ingest_worker",
        event="entered_add_episode_timeout_wrapper",
        state="started",
        episode_uuid=episode_uuid,
        details={
            "name": name,
            "timeout_s": timeout_s,
        },
    )
    # Activate the combined-extraction receipt in THIS (parent) task, BEFORE the
    # bounded await below. If graphiti_client.add_episode runs as a separate Task it
    # gets its own COPIED context, so a receipt created inside that call
    # (or the nested Graphiti add_episode task) would never be visible to the parent
    # task that later runs stamp_and_finalize. Setting the mutable receipt here means
    # both the wait_for child and Graphiti's own child task inherit the same object and
    # mutate it in place, which the parent then reads. (episode_body is the current-
    # episode text used to gate endpoint synthesis.)
    receipt = begin_extraction_receipt(
        receipt_episode_key or name,
        episode_body,
        source_description=source_description,
        relationless_repair_context_loader=relationless_repair_context_loader,
        self_identity=self_identity,
        self_subject_endpoint=self_subject_endpoint,
        self_bind_mode=self_bind_mode,
        turn_role=turn_role,
        inferred_subject_endpoint=inferred_subject_endpoint,
        inferred_bind_mode=inferred_bind_mode,
    )
    fence_kwargs: dict[str, Any] = {}
    # #469: fingerprints of this call's chat requests, written with the twin by the fence.
    # The job-level log when the worker bound one (run_graphiti_extraction); else a log for this call.
    request_log = active_request_log() or GraphitiRequestLog()
    if claim_fence is not None:
        # Built here so the repair-turn provider closes over the live receipt: the extraction
        # fills ``receipt.repair_turn_ids`` and the fence reads it in ``after_write``.
        # #905: the extraction outcome is decided from the same receipt and stored with the link.
        outcome_key = claim_fence.q_uuid
        fence_kwargs = {
            "new_episode_uuid": claim_fence.reserved_twin_uuid,
            "publish_fence": MenhirPublishFence(
                claim_fence,
                gate_fence if gate_fence is not None else GateFence(epoch=0),
                repair_turn_ids_provider=lambda: receipt.repair_turn_ids,
                extraction_outcome_provider=lambda nodes, edges: link_extraction_outcome(
                    receipt, outcome_key, persisted=bool(nodes or edges)
                ),
                request_log=request_log,
                candidate_capture=active_candidate_capture(),
            ),
        }
    try:
        record_lifecycle_event(
            component="ingest_worker",
            event="add_episode_timeout_wrapper",
            state="started",
            episode_uuid=episode_uuid,
            details={
                "name": name,
                "timeout_s": timeout_s,
            },
        )
        # Bound around the whole call: add_episode and any tasks Graphiti spawns see this log.
        with capture_graphiti_requests(request_log):
            result = await await_with_backoff_aware_timeout(
                graphiti_client.add_episode(
                    name=name,
                    episode_body=episode_body,
                    source_description=source_description,
                    reference_time=reference_time,
                    episode_uuid=episode_uuid,
                    attempt=attempt,
                    group_id=group_id,
                    **fence_kwargs,
                ),
                timeout_s=timeout_s,
            )
    except asyncio.TimeoutError as exc:
        # stamp_and_finalize will not run for this episode; drop the receipt so a reused
        # worker task cannot carry stale extraction state into the next episode.
        clear_extraction_receipt()
        record_lifecycle_event(
            component="ingest_worker",
            event="add_episode_timeout_wrapper",
            state="timeout",
            episode_uuid=episode_uuid,
            details={
                "name": name,
                "timeout_s": timeout_s,
            },
        )
        raise TimeoutError(
            "graphiti add_episode timed out after "
            f"{timeout_s:.1f}s; remote completion status unknown"
        ) from exc
    except Exception:  # re-raised; record telemetry for any graphiti failure
        clear_extraction_receipt()
        record_lifecycle_event(
            component="ingest_worker",
            event="add_episode_timeout_wrapper",
            state="failed",
            episode_uuid=episode_uuid,
            details={
                "name": name,
                "timeout_s": timeout_s,
            },
        )
        raise
    else:
        record_lifecycle_event(
            component="ingest_worker",
            event="add_episode_timeout_wrapper",
            state="completed",
            episode_uuid=episode_uuid,
            details={
                "name": name,
                "timeout_s": timeout_s,
            },
        )
        return result
