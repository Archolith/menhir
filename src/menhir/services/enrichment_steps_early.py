"""Pipeline steps 1-2: finalize-from-link and oversized-episode preflight rejection.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from time import perf_counter
from typing import Any

from menhir.infrastructure.episode_lifecycle import twin_link_completed
from menhir.infrastructure.telemetry import (
    record_failure_event,
    record_lifecycle_event,
    record_mcp_event,
)
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
)
from menhir.services.enrichment_steps_extraction import embed_episode_content
from menhir.services.enrichment_steps_finalize import (
    _fenced_write_off_loop,
    _coverage_receipt,
)
from menhir.services.enrichment_steps_helpers import (
    claimed_namespace,
    _executor_kw,
    _compose_ctx_episode_body,
    build_episode_preflight_rejection,
)
from menhir.services.enrichment_steps_stamp import stamp_and_finalize


# ---------------------------------------------------------------------------
# Pipeline step 1 — finalize-from-link (replaces the by-name reconcile)
# ---------------------------------------------------------------------------

async def finalize_from_link(ctx: EnrichmentContext) -> bool:
    """Finish an episode whose claim already carries a twin link. Returns True if handled.

    The publish transaction linked the queue node to its twin atomically, so a claim that returns a
    ``resolved_episode_uuid`` skips preflight, extraction and ``add_episode`` and only needs the
    post-publish steps. The artifact set is read back from the linked twin; when the read returns
    nothing (queue node marked, or twin gone) the job stops without writing anything.

    #905: a link that is not a completion (empty twin, collapsed or unrecorded outcome) is cleared
    with its empty twin under the claim fence, and False is returned so this claim re-extracts.
    #906: the steps run on the names, contents and facts stored on the linked artifact.
    """

    if not ctx.claimed.get("resolved_episode_uuid"):
        return False
    if ctx.claim_fence is not None:
        # Read before the artifact: the steps write its text back, so an erase that completes
        # after this read must move the epoch they are checked against.
        gate = await asyncio.to_thread(
            ctx.graph_adapter.backend.read_gate_fence, ctx.claim_fence.namespace_key
        )
        ctx = replace(ctx, gate_fence=gate)
    artifact = await asyncio.to_thread(
        ctx.graph_adapter.linked_twin_artifact, ctx.episode_uuid
    )
    if artifact is None:
        logger.info(
            "Finalize-from-link found no live linked twin; stopping without writes episode_id=%s",
            ctx.episode_uuid,
        )
        return True
    if not twin_link_completed(artifact):
        resolved = str(artifact["resolved_episode_uuid"])
        # The twin delete runs gated: an erase in flight (erasing_ops) or one that completed since
        # the gate read moves the epoch, and the fence refuses the delete with FenceLost.
        cleared = await _fenced_write_off_loop(
            ctx,
            lambda ex: ctx.graph_adapter.clear_uncompleted_twin_link(
                ctx.episode_uuid, resolved, **_executor_kw(ex)
            ),
        )
        logger.info(
            "Finalize-from-link refused an uncompleted link episode_id=%s twin=%s outcome=%s "
            "cleared=%s",
            ctx.episode_uuid,
            resolved,
            artifact.get("extraction_outcome"),
            cleared,
        )
        # Not cleared: the link changed under us; stop without writes like a missing twin.
        return not cleared
    from menhir.domain.namespace import namespace_to_group_id

    namespace = claimed_namespace(ctx)
    group_id = namespace_to_group_id(namespace if namespace != "default" else None)
    entity_details = artifact.get("entity_details") or {}
    edge_details = artifact.get("edge_details") or {}

    def _text(details: dict[str, Any], uuid: str, key: str) -> str:
        return str((details.get(uuid) or {}).get(key) or "")

    result = SimpleNamespace(
        episode=SimpleNamespace(uuid=str(artifact["resolved_episode_uuid"])),
        nodes=[
            SimpleNamespace(
                uuid=str(u),
                name=_text(entity_details, str(u), "name"),
                content=_text(entity_details, str(u), "content"),
            )
            for u in (artifact.get("entity_uuids") or [])
        ],
        edges=[
            SimpleNamespace(
                uuid=str(u),
                fact=_text(edge_details, str(u), "fact"),
                name=_text(edge_details, str(u), "name"),
                fact_source=(edge_details.get(str(u)) or {}).get("fact_source"),
                source_node_uuid=_text(edge_details, str(u), "source_node_uuid"),
                target_node_uuid=_text(edge_details, str(u), "target_node_uuid"),
            )
            for u in (artifact.get("edge_uuids") or [])
        ],
        # The MENTIONS edges the publish created: they take the same metadata stamp as a fresh run.
        episodic_edges=[
            SimpleNamespace(uuid=str(u)) for u in (artifact.get("episodic_edge_uuids") or [])
        ],
        self_bound=bool(artifact.get("self_bound")),
        policy_empty_reason=artifact.get("policy_empty_reason"),
    )
    async with ctx.ingest_gate.acquire(group_id):
        await stamp_and_finalize(ctx, result, from_link=True)
    return True

# ---------------------------------------------------------------------------
# Pipeline step 2 — preflight rejection for oversized episodes
# ---------------------------------------------------------------------------

async def run_preflight_rejection(ctx: EnrichmentContext) -> bool:
    """Reject oversized episodes before Graphiti. Returns True if rejected."""

    preflight_rejection = build_episode_preflight_rejection(
        _compose_ctx_episode_body(ctx),
        ctx.graphiti_episode_max_estimated_tokens,
    )
    if preflight_rejection is not None:
        # An oversized episode is parked before the main path embeds it. Embed it here (the
        # embed truncates and never raises), so the source-memory lane can still recall its
        # text (#662). No raw-capture copy: it was never retired if the episode later succeeded.
        await embed_episode_content(ctx)

        failed = await asyncio.to_thread(
            ctx.graph_adapter.mark_episode_failed,
            ctx.episode_uuid,
            str(preflight_rejection["error"]),
            worker_id=ctx.worker_id,
            claim_started_at=ctx.claimed.get("processing_started_at"),
            coverage=_coverage_receipt(
                ctx,
                outcome="failed",
                reason="preflight_rejected",
            ),
        )
        if not failed:
            logger.info(
                "Skipping oversized preflight failure write after ownership lost episode_id=%s worker=%s",
                ctx.episode_uuid,
                ctx.worker_id,
            )
            return True
        duration_ms = int((perf_counter() - ctx.started) * 1000)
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
            error=str(preflight_rejection["error"]),
        )
        record_failure_event(
            operation="episode_enrichment",
            episode_uuid=ctx.episode_uuid,
            failure_stage="graphiti_preflight_rejected",
            classification="terminal",
            retryable=False,
            processing_attempt=ctx.processing_attempts,
            queue_depth=ctx.get_queue_depth(),
            worker_id=ctx.worker_id,
            error_type=str(preflight_rejection["code"]),
            error=str(preflight_rejection["error"]),
            details={
                "source": ctx.claimed.get("source"),
                "session_id": ctx.claimed.get("session_id"),
                "user_id": ctx.claimed.get("user_id"),
                "duration_ms": duration_ms,
                "estimated_tokens": preflight_rejection["estimated_tokens"],
                "limit": preflight_rejection["limit"],
                "char_count": preflight_rejection["char_count"],
            },
            namespace=ctx.claim_fence.namespace_key if ctx.claim_fence else None,
            gate_epoch=ctx.failure_text_epoch,
        )
        record_lifecycle_event(
            component="ingest_worker",
            event="episode_preflight_rejected",
            state="failed",
            episode_uuid=ctx.episode_uuid,
            details={
                "estimated_tokens": preflight_rejection["estimated_tokens"],
                "limit": preflight_rejection["limit"],
                "char_count": preflight_rejection["char_count"],
            },
        )
        logger.warning(
            "Rejected oversized episode before Graphiti extraction episode_id=%s estimated_tokens=%s limit=%s",
            ctx.episode_uuid,
            preflight_rejection["estimated_tokens"],
            preflight_rejection["limit"],
        )
        return True
    return False
