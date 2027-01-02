"""Pipeline step 3 Graphiti extraction and source-memory embedding.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from hashlib import sha256
from typing import (
    Any,
    Callable,
)

from menhir.domain.self_identity import (
    inferred_subject_endpoint_for_claim,
    self_context_for_pending_episode,
    self_subject_endpoint_for_claim,
)
from menhir.infrastructure.self_binding import (
    SelfBindMode,
    resolve_bind_mode,
    resolve_inferred_mode,
)
from menhir.domain.secret_scrub import embed_input_text
from menhir.domain.turn_role import resolve_turn_role
from menhir.infrastructure.evidence_publication_intents import (
    PublicationDispatchSuppressed,
    PublicationQuarantined,
)
from menhir.infrastructure.graphiti_candidate_capture import (
    CandidateCapture,
    bound_candidate_capture,
)
from menhir.infrastructure.graphiti_request_log import active_request_log
from menhir.infrastructure.publish_fence import FenceLost
from menhir.infrastructure.send_guard import (
    SEND_CHECK_FAILED,
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.services.embedding_identity import (
    comparable_model,
    embedder_model_name,
)
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
    replay_capture_enabled,
)
from menhir.services.enrichment_steps_failure import add_episode_with_timeout
from menhir.services.enrichment_steps_finalize import _stamp_progress
from menhir.services.enrichment_steps_helpers import (
    _compose_ctx_episode_body,
    claimed_namespace,
    coerce_reference_time,
)
from menhir.services.enrichment_steps_stamp import stamp_and_finalize


def _publish_fence_guard(ctx: EnrichmentContext) -> Callable[[], None]:
    """Refuse every send of this extraction once its claim or gate fence no longer holds."""

    def _check() -> None:
        try:
            ctx.graph_adapter.backend.check_publish_fence(ctx.claim_fence, ctx.gate_fence)
        except FenceLost as exc:
            raise SendRefused(exc.reason) from exc
        except Exception as exc:
            # The worker handles FenceLost, so the real fault is only named here.
            logger.warning("Erase check failed before a send: %s", type(exc).__name__)
            raise SendRefused(SEND_CHECK_FAILED) from FenceLost(SEND_CHECK_FAILED)

    return _check


# ---------------------------------------------------------------------------
# Pipeline step 3 — Graphiti extraction (under ingest lock)
# ---------------------------------------------------------------------------

async def run_graphiti_extraction(
    ctx: EnrichmentContext,
    *,
    finalize_under_gate: bool,
) -> Any:
    """Acquire the ingest gate and run the Graphiti add_episode pipeline.

    The gate bounds total concurrent extractions and serializes per ``group_id``
    (namespace), so episodes in different namespaces extract in parallel while
    same-namespace episodes never race on entity dedup. Production workers set
    ``finalize_under_gate`` so correlation and graph-mutating finalization remain
    in that same namespace-critical section. Extraction-only tests opt out
    explicitly so a production caller cannot accidentally skip the wider gate.
    """

    from menhir.domain.namespace import namespace_to_group_id

    namespace = claimed_namespace(ctx)
    group_id = namespace_to_group_id(namespace if namespace != "default" else None)

    self_bind_mode = resolve_bind_mode(
        getattr(ctx, "canonical_self_binding_mode", None)
    )
    # Validate before any shadow candidate search, publication intent, or native dispatch.
    # None means genuinely ineligible. A collision in an eligible projection raises and is
    # parked by the worker's existing failure path; it must not disable self-fork prevention.
    # The endpoint changes behavior, so off/observe still do not construct one.
    inferred_mode = resolve_inferred_mode(getattr(ctx, "inferred_self_mode", None))
    self_subject_endpoint = (
        self_subject_endpoint_for_claim(
            ctx.claimed, exclude_agent_quoted=inferred_mode is SelfBindMode.ENFORCE
        )
        if self_bind_mode is SelfBindMode.ENFORCE
        else None
    )

    await _stamp_progress(
        ctx,
        stage="graphiti_extracting",
        substage="awaiting_graphiti_response",
        progress=20.0,
        steps_completed=1,
        llm_active_task="memory: graphiti add_episode",
    )
    record_lifecycle_event(
        component="ingest_worker",
        event="graphiti_extracting",
        state="started",
        episode_uuid=ctx.episode_uuid,
    )
    # #469 D0 (b): the replay unit is the whole job, gate to READY (stamp_and_finalize included).
    replay_capture = CandidateCapture() if replay_capture_enabled(ctx) else None
    job_log = active_request_log()
    if replay_capture is not None and job_log is not None:
        # Keep response bodies and vectors for the retained observation (Phase 3).
        job_log.retain_bodies = True
    async with ctx.ingest_gate.acquire(group_id), bound_candidate_capture(replay_capture):
        if ctx.claim_fence is not None:
            # G-publish needs the erasure epoch as seen at gate entry; the fence compares it again
            # inside the publish transaction. ctx is frozen, so the stamped copy is local.
            gate_fence = await asyncio.to_thread(
                ctx.graph_adapter.backend.read_gate_fence, ctx.claim_fence.namespace_key
            )
            ctx = replace(ctx, gate_fence=gate_fence)
            # CF-324: refuse before the paid extraction, not only at publish. A held erasing_op,
            # a marker on q or a lost claim raises FenceLost; the worker requeues with backoff.
            await asyncio.to_thread(
                ctx.graph_adapter.backend.check_publish_fence, ctx.claim_fence, gate_fence
            )
        logger.info("Episode enrichment acquired ingest gate episode_id=%s group_id=%s", ctx.episode_uuid, group_id)
        record_lifecycle_event(
            component="ingest_worker",
            event="ingest_lock",
            state="acquired",
            episode_uuid=ctx.episode_uuid,
        )
        record_lifecycle_event(
            component="ingest_worker",
            event="before_add_episode_timeout_wrapper",
            state="started",
            episode_uuid=ctx.episode_uuid,
            details={"name": str(ctx.claimed.get("name") or ctx.episode_uuid)},
        )
        record_lifecycle_event(
            component="ingest_worker",
            event="dispatch_add_episode_timeout_wrapper",
            state="started",
            episode_uuid=ctx.episode_uuid,
            details={"name": str(ctx.claimed.get("name") or ctx.episode_uuid)},
        )

        try:
            turn_evidence_uuid = str(
                ctx.claimed.get("turn_evidence_uuid") or ""
            ).strip()
            relationless_repair_context_loader: (
                Callable[[], tuple[tuple[str, str], ...]] | None
            ) = None
            if turn_evidence_uuid:
                repair_namespace = namespace

                def _load_relationless_repair_context() -> tuple[tuple[str, str], ...]:
                    # turn_evidence_uuid is caller-supplied. Scoping the read to THIS episode's
                    # namespace is what stops a foreign turn's text entering this extraction
                    # (CF-236); the admission gate governs trust tier, not this path.
                    # (turn_id, text) pairs: the receipt records the ids so the publish fence can
                    # write the repair turns' READ_CONTEXT edges. The pairs carry no role, so the
                    # roles are read back by turn id to keep the "role: text" prompt format.
                    pairs = ctx.graph_adapter.load_preceding_turn_evidence_context_with_ids(
                        turn_evidence_uuid,
                        namespace=repair_namespace,
                        limit=2,
                    )
                    roles = ctx.graph_adapter.backend.read_turn_evidence_roles(
                        [turn_id for turn_id, _ in pairs]
                    )
                    return tuple(
                        (turn_id, f"{roles[turn_id]}: {str(text or '').strip()}")
                        for turn_id, text in pairs
                        if roles.get(turn_id) and str(text or "").strip()
                    )

                relationless_repair_context_loader = _load_relationless_repair_context

            episode_name = str(ctx.claimed.get("name") or ctx.episode_uuid)
            source_description = str(ctx.claimed.get("source") or "claude-code")
            reference_time = coerce_reference_time(
                ctx.claimed.get("reference_time") or ctx.claimed.get("queued_at")
            )
            publication_intent = None
            if ctx.evidence_publication_intents is not None:
                # #602: begin takes the namespace fence lock; keep it off the loop.
                publication_intent = await asyncio.to_thread(
                    ctx.evidence_publication_intents.begin,
                    episode_uuid=ctx.episode_uuid,
                    namespace=namespace,
                    expected_name=episode_name,
                    source_description=source_description,
                    reference_time=reference_time,
                )
                if not publication_intent.dispatch_allowed:
                    raise PublicationDispatchSuppressed(
                        "Graphiti dispatch refused because publication intent "
                        f"{publication_intent.intent_key!r} is already "
                        f"{publication_intent.status}"
                    )

            self_identity = self_context_for_pending_episode(
                source=ctx.claimed.get("source"),
                namespace=namespace,
                episode_uuid=ctx.episode_uuid,
                turn_evidence_uuid=str(
                    ctx.claimed.get("turn_evidence_uuid") or ""
                ).strip() or None,
            )
            turn_role = resolve_turn_role(ctx.claimed)
            inferred_subject_endpoint = None
            if inferred_mode is not SelfBindMode.OFF:
                inferred_candidate = inferred_subject_endpoint_for_claim(
                    ctx.claimed,
                    turn_role=turn_role,
                    anchored_endpoint=self_subject_endpoint,
                )
                if inferred_mode is SelfBindMode.ENFORCE:
                    inferred_subject_endpoint = inferred_candidate
                else:
                    record_lifecycle_event(
                        component="self_binding",
                        event="inferred_self_decision",
                        state="would_offer" if inferred_candidate else "not_offered",
                        episode_uuid=ctx.episode_uuid,
                        details={"namespace": namespace},
                    )
            # Only the send itself is guarded; finalize_remote_outcome and stamp_and_finalize
            # run unguarded.
            guard_scope = (
                bind_send_guard(_publish_fence_guard(ctx))
                if ctx.claim_fence is not None
                else contextlib.nullcontext()
            )
            with guard_scope:
                graphiti_result = await add_episode_with_timeout(
                    ctx.graphiti_client,
                    name=episode_name,
                    episode_body=_compose_ctx_episode_body(ctx),
                    source_description=source_description,
                    reference_time=reference_time,
                    episode_uuid=ctx.episode_uuid,
                    attempt=ctx.processing_attempts,
                    timeout_s=ctx.graphiti_add_episode_timeout_s,
                    group_id=group_id,
                    relationless_repair_context_loader=relationless_repair_context_loader,
                    self_identity=self_identity,
                    self_subject_endpoint=self_subject_endpoint,
                    self_bind_mode=self_bind_mode,
                    turn_role=turn_role,
                    inferred_subject_endpoint=inferred_subject_endpoint,
                    inferred_bind_mode=inferred_mode,
                    **(
                        {"claim_fence": ctx.claim_fence, "gate_fence": ctx.gate_fence}
                        if ctx.claim_fence is not None
                        else {}
                    ),
                )
            if publication_intent is not None:
                publication_transition = await asyncio.to_thread(
                    ctx.evidence_publication_intents.finalize_remote_outcome,
                    publication_intent,
                    remote_episode_uuid=str(graphiti_result.episode.uuid),
                )
                if not publication_transition.finalized:
                    logger.warning(
                        "Graphiti evidence quarantined episode_id=%s remote_episode_id=%s "
                        "reason=%s candidates=%s tombstones=%s",
                        ctx.episode_uuid,
                        graphiti_result.episode.uuid,
                        publication_transition.reason,
                        publication_transition.candidate_count,
                        publication_transition.tombstone_count,
                    )
                    # Quarantined artifacts are not this episode's evidence: stamping them and
                    # marking READY would publish what the intent just withdrew. Fail instead;
                    # the message carries no retryable marker (and no ids, whose digits could spell
                    # one), so the episode parks for review.
                    raise PublicationQuarantined(
                        "Graphiti evidence quarantined by publication intent "
                        f"(reason: {publication_transition.reason or 'unspecified'})"
                    )
        except Exception:  # re-raised; record telemetry for any graphiti failure
            record_lifecycle_event(
                component="ingest_worker",
                event="dispatch_add_episode_timeout_wrapper",
                state="failed",
                episode_uuid=ctx.episode_uuid,
                details={"name": str(ctx.claimed.get("name") or ctx.episode_uuid)},
            )
            raise
        else:
            record_lifecycle_event(
                component="ingest_worker",
                event="dispatch_add_episode_timeout_wrapper",
                state="completed",
                episode_uuid=ctx.episode_uuid,
                details={"name": str(ctx.claimed.get("name") or ctx.episode_uuid)},
            )
        finally:
            record_lifecycle_event(
                component="ingest_worker",
                event="dispatch_add_episode_timeout_wrapper",
                state="finally",
                episode_uuid=ctx.episode_uuid,
                details={"name": str(ctx.claimed.get("name") or ctx.episode_uuid)},
            )
        logger.info("Episode enrichment graphiti call returned episode_id=%s", ctx.episode_uuid)
        record_lifecycle_event(
            component="ingest_worker",
            event="before_add_episode_timeout_wrapper",
            state="completed",
            episode_uuid=ctx.episode_uuid,
        )
        record_lifecycle_event(
            component="ingest_worker",
            event="graphiti_add_episode",
            state="completed",
            episode_uuid=ctx.episode_uuid,
        )
        if replay_capture is not None:
            # The add_episode part of the unit is over; later reads belong to finalization.
            replay_capture.begin_finalize()
        if finalize_under_gate:
            await stamp_and_finalize(ctx, graphiti_result)
    return graphiti_result


# ---------------------------------------------------------------------------
# Source-memory lane: episode content embedding (best-effort, never fatal)
# ---------------------------------------------------------------------------

def _episode_embedder_model_name(graphiti_client: Any) -> str:
    """Best-effort embedder model name; 'unknown' when it cannot be resolved."""
    return embedder_model_name(graphiti_client)


#: Bound on the embedder call so a hung endpoint cannot stall the enrichment worker.
_SOURCE_MEMORY_EMBED_TIMEOUT_S = 10.0


async def embed_episode_content(ctx: EnrichmentContext) -> None:
    """Embed the episode's raw content for the source-memory recall lane.

    Runs unless the context turns ``source_memories_enabled`` off. Skips evidence
    projections (the SET-side guard in ``set_episode_content_embedding`` is the backstop)
    and episodes that already carry an embedding, so the step is idempotent across
    retries. Each embedder attempt uses the 10s backoff-aware deadline. Retry one
    timeout locally so a transient stall does not leave a READY receipt unsearchable.
    Final failures are logged and swallowed without requeuing graph enrichment.
    """
    if not getattr(ctx, "source_memories_enabled", True):
        return
    try:
        claimed = ctx.claimed
        if claimed.get("is_evidence_projection"):
            return
        current_model = comparable_model(_episode_embedder_model_name(ctx.graphiti_client))
        has_embedding = await asyncio.to_thread(
            ctx.graph_adapter.episode_has_content_embedding,
            ctx.episode_uuid,
            # Model-aware only when the model resolves (audit F2); otherwise today's check.
            *((current_model,) if current_model else ()),
        )
        if has_embedding:
            return
        stored_content = str(claimed.get("content") or "")
        content = embed_input_text(stored_content)
        if not content.strip():
            return
        # since=None: only this memory's own text is sent, so no other read's epoch applies.
        with bind_send_guard(
            ids_readable_guard(ctx.graph_adapter.readable_ids, [ctx.episode_uuid], since=None)
        ):
            try:
                embedding = await await_with_backoff_aware_timeout(
                    ctx.graphiti_client.embed_query(content),
                    timeout_s=_SOURCE_MEMORY_EMBED_TIMEOUT_S,
                )
            except TimeoutError:
                logger.info(
                    "Retrying timed-out source-memory embedding episode_id=%s", ctx.episode_uuid
                )
                embedding = await await_with_backoff_aware_timeout(
                    ctx.graphiti_client.embed_query(content),
                    timeout_s=_SOURCE_MEMORY_EMBED_TIMEOUT_S,
                )
        if not embedding:
            return
        model = _episode_embedder_model_name(ctx.graphiti_client)
        await asyncio.to_thread(
            ctx.graph_adapter.set_episode_content_embedding,
            ctx.episode_uuid,
            embedding,
            model,
            expected_content=stored_content,
            embedding_input_sha256=sha256(content.encode("utf-8")).hexdigest(),
        )
    except Exception as exc:  # noqa: BLE001 - embedding failure must not requeue enrichment
        logger.warning(
            "Source-memory episode embedding skipped episode_id=%s: %s",
            ctx.episode_uuid,
            type(exc).__name__,
        )
