"""Pipeline step 4 stamp-and-finalize orchestration.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from time import perf_counter
from typing import Any

from menhir.domain.models import FreshnessState
from menhir.infrastructure.self_binding import (
    SelfBindMode,
    resolve_inferred_mode,
)
from menhir.domain.utils import source_confidence_for
from menhir.infrastructure.publish_fence import FenceLost
from menhir.infrastructure.telemetry import (
    record_lifecycle_event,
    record_mcp_event,
    record_memory_revision,
)
from menhir.infrastructure.graphiti_extraction_policy import (
    policy_empty_reason,
    clear_extraction_receipt,
    get_extraction_receipt,
)
from menhir.services.enrichment_steps_context import (
    logger,
    CombinedExtractionCollapsedError,
    EnrichmentContext,
)
from menhir.services.enrichment_steps_finalize import (
    _fenced_write_off_loop,
    _record_retention_fenced,
    _fence_check,
    _repair_turn_ids,
    _mark_ready,
)
from menhir.services.enrichment_steps_helpers import (
    _executor_kw,
    _compose_ctx_episode_body,
    _compensate_if_erased,
    _receipt_self_bound,
    _receipt_raw_nonempty,
)
from menhir.services.enrichment_steps_repair import (
    _repair_synthetic_edge_facts,
    _anchor_to_structural_entities,
)


async def stamp_and_finalize(
    ctx: EnrichmentContext,
    graphiti_result: Any,
    *,
    from_link: bool = False,
) -> None:
    """Stamp metadata, rehydrate compressed nodes, and mark episode ready."""

    def _compensate(resolved_episode_uuid: str) -> None:
        # Protocol 2: the twin was linked inside the publish transaction and the erase's closure
        # covers it, so compensation is neither needed nor reachable from finalize-from-link.
        if from_link or ctx.claim_fence is not None:
            return
        _compensate_if_erased(ctx, resolved_episode_uuid)

    stamped_ok = ctx.graph_adapter.update_episode_processing(
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        stage="stamping",
        substage="graphiti_response_received",
        progress=55.0,
        steps_total=ctx.processing_steps_total,
        steps_completed=2,
        clear_llm_active=True,
    )
    if not stamped_ok:
        # CF-233: the stamp did not apply. The sibling terminal writes
        # (mark_episode_ready/mark_episode_failed) have the identical bool contract and
        # every caller checks it; these five discarded it, so a worker whose lease had
        # already gone kept running the pipeline -- LLM calls included -- until the
        # terminal write finally refused.
        #
        # Reported, NOT acted on, because False is ambiguous: episode_stamping returns
        # it for lost ownership, for a missing node, AND for a call with no fields to
        # set. Treating it as proof of ownership loss would repeat CF-205 exactly.
        logger.warning(
            "Episode progress stamp did not apply episode_id=%s worker=%s; "
            "the episode is no longer owned by this worker or no longer exists",
            ctx.episode_uuid,
            ctx.worker_id,
        )

    resolved_episode_uuid = graphiti_result.episode.uuid
    extracted_nodes = graphiti_result.nodes
    extracted_edges = graphiti_result.edges
    extracted_episodic_edges = graphiti_result.episodic_edges

    # Consume the combined-extraction receipt exactly once (populated inside Graphiti's
    # child task by the sanitation validator). It lets us tell a legitimate empty
    # extraction apart from a collapse where the LLM extracted content that resolution
    # then dropped. Read + clear here regardless of which branch we take below.
    receipt = get_extraction_receipt()
    clear_extraction_receipt()
    raw_extraction_nonempty = _receipt_raw_nonempty(receipt, ctx.episode_uuid)

    # Replaces the old ownership read: owner, claim instant, ENRICHING, no marker, epoch unmoved.
    _fence_check(ctx)

    # #906: from-link has no receipt; the publish recorded whether this extraction bound a self.
    self_bound = (
        bool(getattr(graphiti_result, "self_bound", False))
        if from_link
        else _receipt_self_bound(receipt)
    )
    if self_bound and resolve_inferred_mode(
        getattr(ctx, "inferred_self_mode", None)
    ) is not SelfBindMode.OFF:
        # Best-effort two-tier self link; never fails the episode.
        link_self_tiers = getattr(ctx.graph_adapter, "link_self_tiers", None)
        if link_self_tiers is not None:
            namespace = str(ctx.claimed.get("namespace") or "default")
            try:
                await _fenced_write_off_loop(
                    ctx, lambda ex: link_self_tiers(namespace, **_executor_kw(ex))
                )
            except FenceLost:
                raise  # the worker requeues; never swallowed as a best-effort failure
            except Exception:
                logger.debug(
                    "link_self_tiers failed episode_id=%s", ctx.episode_uuid, exc_info=True
                )

    if not extracted_nodes and not extracted_edges:
        empty_reason = policy_empty_reason(receipt) if raw_extraction_nonempty else None
        if from_link:
            # The policy label the publish recorded with the link (#905).
            empty_reason = getattr(graphiti_result, "policy_empty_reason", None) or None
        if empty_reason is not None and receipt is None:
            logger.info(
                "Policy-empty enrichment (success, from link) episode_id=%s reason=%s",
                ctx.episode_uuid,
                empty_reason,
            )
        elif empty_reason is not None:
            # Policy-empty: the extraction produced entities but no persistable content.
            # Cases: (a) assistant turn with only self-label and no relationship, (b) every
            # usable edge was user->X echo suppressed by design, (c) any-source turn where
            # BOTH the initial and the repair extraction produced only self-labels with zero
            # edges (e.g. evidence projection of "Thanks again for your help!"), (d) a claimless
            # question whose repair returned an empty payload, (e) a turn that is only a name
            # ("Paul Frankl") where both passes returned just that entity.
            logger.info(
                "Policy-empty enrichment (success) episode_id=%s reason=%s "
                "(raw_edges=%d suppressed=%d self_only_relationless=%s "
                "initial_self_only=%s repair_self_only=%s repair_attempted=%s "
                "repair_payload_empty=%s context_unsupported_edges_suppressed=%d)",
                ctx.episode_uuid,
                empty_reason,
                receipt.raw_edge_count,
                receipt.self_echo_edges_suppressed,
                receipt.assistant_self_only_relationless,
                receipt.initial_self_only_entities,
                receipt.repair_self_only_entities,
                receipt.relationless_repair_attempted,
                receipt.repair_payload_empty,
                receipt.context_unsupported_edges_suppressed,
            )
        elif raw_extraction_nonempty:
            # Collapse: the LLM DID return entities/edges but resolution persisted nothing.
            # This is a linkage/provenance failure, not an empty episode — surface it as an
            # explicit retryable failure instead of masking it as "zero-extraction success"
            # (which would permanently lose the content). Enters the standard failure path.
            #
            # `relationless` names the sub-case where the model returned entities and NO edge at all
            # even after the combined extractor's one bounded corrective pass. The raw shape alone
            # does NOT prove the source text stated no relation: gpt-4o-mini repeatedly returned
            # `new app` with no edge for "I'm actually using a new app I recently downloaded."
            # The wrapper now repairs that under-extraction once with a focused prompt. If it still
            # cannot produce a grounded relationship, the episode remains a visible non-retryable
            # failure rather than burning the scheduler retry budget or silently losing content.
            # A titled list no longer reaches here: sanitation emits the membership its syntax states.
            relationless = receipt.raw_entity_count > 0 and receipt.raw_edge_count == 0
            raise CombinedExtractionCollapsedError(
                ("relationless_extraction " if relationless else "combined_extraction_collapsed ")
                + f"episode_id={ctx.episode_uuid} "
                f"retryable={'false' if relationless else 'true'} "
                f"raw_entities={receipt.raw_entity_count} "
                f"raw_edges={receipt.raw_edge_count} "
                f"list_membership_edges_added={receipt.list_membership_edges_added} "
                f"malformed_entities_dropped={receipt.malformed_entities_dropped} "
                f"malformed_edges_dropped={receipt.malformed_edges_dropped} "
                f"endpoints_synthesized={receipt.endpoints_synthesized} "
                f"orphan_nodes_dropped={receipt.orphan_nodes_dropped} "
                f"relationless_repair_attempted={str(receipt.relationless_repair_attempted).lower()} "
                f"relationless_repair_succeeded={str(receipt.relationless_repair_succeeded).lower()} "
                f"assistant_self_only_relationless="
                f"{str(receipt.assistant_self_only_relationless).lower()} "
                f"initial_self_only_entities="
                f"{str(receipt.initial_self_only_entities).lower()} "
                f"repair_self_only_entities="
                f"{str(receipt.repair_self_only_entities).lower()} "
                f"context_unsupported_edges_suppressed="
                f"{receipt.context_unsupported_edges_suppressed} "
                "resolved_nodes=0 resolved_edges=0"
            )
        # PART 1: Zero-extraction is a successful empty determination, not a failure.
        # The episode may have had no memorable content (e.g., an "ok thanks" response),
        # which is a valid outcome, not a breakage condition.
        logger.info(
            "Zero-extraction enrichment (success) episode_id=%s — Graphiti returned no nodes or edges",
            ctx.episode_uuid,
        )
        # Durable label on the READY row (the log line above is not): lets audits find these and
        # keeps reset_zero_extraction_episodes from requeueing a decided outcome.
        marked_ready = await _mark_ready(
            ctx,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=0,
            edges_touched=0,
            node_uuids=[],
            edge_uuids=[],
            repair_turn_ids=_repair_turn_ids(receipt),
            from_link=from_link,
            policy_empty_reason=empty_reason,
        )
        if not marked_ready:
            logger.info(
                "Skipping zero-extraction ready write after ownership lost episode_id=%s worker=%s",
                ctx.episode_uuid,
                ctx.worker_id,
            )
            # #602: compensation can seal the namespace fence; keep it off the loop.
            await asyncio.to_thread(_compensate, resolved_episode_uuid)
            return
        duration_ms = int((perf_counter() - ctx.started) * 1000)
        # Record as successful empty extraction with a reason receipt
        record_mcp_event(
            kind="background",
            operation="episode_enrichment",
            payload={
                "episode_uuid": ctx.episode_uuid,
                "processing_attempts": ctx.processing_attempts,
                "queue_depth": ctx.get_queue_depth(),
            },
            result={"empty_extraction": True},
            duration_ms=duration_ms,
            success=True,
        )
        # DO NOT emit record_failure_event — zero-extraction is not a failure
        # The _failed_enrichments counter is untouched (only incremented by caller on exceptions)
        record_lifecycle_event(
            component="ingest_worker",
            event="episode_empty",
            state="completed",
            episode_uuid=ctx.episode_uuid,
            details={"reason": "empty_extraction", "policy_empty_reason": empty_reason},
        )
        return

    node_uuids = [resolved_episode_uuid] + [node.uuid for node in extracted_nodes]
    edge_uuids = [edge.uuid for edge in extracted_edges] + [
        edge.uuid for edge in extracted_episodic_edges
    ]
    stamp_kwargs: dict[str, object] = {}
    if ctx.claimed.get("bootstrap_scope") is not None:
        stamp_kwargs["bootstrap_scope"] = ctx.claimed.get("bootstrap_scope")
    stamped = await _fenced_write_off_loop(ctx, lambda ex: ctx.graph_adapter.stamp_ingest_metadata(
        node_uuids=node_uuids,
        edge_uuids=edge_uuids,
        session_id=str(ctx.claimed.get("session_id") or ""),
        user_id=str(ctx.claimed.get("user_id") or ""),
        source=str(ctx.claimed.get("source") or "claude-code"),
        source_confidence=source_confidence_for(str(ctx.claimed.get("source") or "claude-code")),
        namespace=str(ctx.claimed.get("namespace") or "default"),
        **stamp_kwargs,
        **_executor_kw(ex),
    ))
    await asyncio.to_thread(
        _record_retention_fenced, ctx, [node.uuid for node in extracted_nodes]
    )
    # M6 Phase 5: Record scope assignment for extracted entity nodes
    if ctx.settings_record_revisions:
        for node in extracted_nodes:
            record_memory_revision(
                node_uuid=node.uuid,
                field="scope",
                old_value=None,
                new_value="SESSION",
                changed_by="ingest",
                episode_uuid=ctx.episode_uuid,
            )
    stamped_ok = ctx.graph_adapter.update_episode_processing(
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        stage="post_process",
        substage="metadata_stamped",
        progress=75.0,
        steps_total=ctx.processing_steps_total,
        steps_completed=3,
    )
    if not stamped_ok:
        # CF-233: the stamp did not apply. The sibling terminal writes
        # (mark_episode_ready/mark_episode_failed) have the identical bool contract and
        # every caller checks it; these five discarded it, so a worker whose lease had
        # already gone kept running the pipeline -- LLM calls included -- until the
        # terminal write finally refused.
        #
        # Reported, NOT acted on, because False is ambiguous: episode_stamping returns
        # it for lost ownership, for a missing node, AND for a call with no fields to
        # set. Treating it as proof of ownership loss would repeat CF-205 exactly.
        logger.warning(
            "Episode progress stamp did not apply episode_id=%s worker=%s; "
            "the episode is no longer owned by this worker or no longer exists",
            ctx.episode_uuid,
            ctx.worker_id,
        )
    # Best-effort LLM repair of synthetic edge facts. #878: its writes are provenance only, so a
    # write error is logged, not an enrichment failure. #906: an edge that already carries a
    # fact_source was handled by an earlier attempt; from-link must not relabel it.
    _fence_check(ctx)
    try:
        await _repair_synthetic_edge_facts(
            ctx,
            [e for e in extracted_edges if not getattr(e, "fact_source", None)],
            _compose_ctx_episode_body(ctx),
        )
    except Exception:
        logger.warning(
            "Edge fact repair failed (best-effort) episode_id=%s", ctx.episode_uuid, exc_info=True
        )
    # Best-effort structural anchoring
    _fence_check(ctx)
    _anchor_to_structural_entities(
        ctx, [node.uuid for node in extracted_nodes], _compose_ctx_episode_body(ctx),
    )
    # Best-effort semantic correlation check (Step 8)
    # After nodes are committed, check if they correlate with existing entities.
    # Correlations create RELATES_TO edges (0.7–0.85 sim) or trigger merge (>0.95 sim).
    # Conflict-range pairs (0.85–0.95) are queued for LLM review below (#655).
    conflict_pairs: list[tuple[str, str]] = []
    _fence_check(ctx)
    try:
        from menhir.services.correlation_service import CorrelationService
        correlation_service = CorrelationService(
            correlation_repo=ctx.graph_adapter,
            graphiti_client=ctx.graphiti_client,
            llm=ctx.llm,  # Part 2: Pass LLM for judge-gated merge
        )
        # Part 1: namespace-scoped correlation search (deterministic veto gate)
        namespace = str(ctx.claimed.get("namespace") or "default")
        for node in extracted_nodes:
            # Part 5: kill the episode-body fallback — skip correlation for unnamed nodes
            node_name = str(getattr(node, "name", "") or "").strip()
            node_content = str(getattr(node, "content", "") or "").strip()
            if not node_name and not node_content:
                # Node has no identity claim — skip correlation
                continue
            node_query = node_name or node_content
            corr_result = await correlation_service.check_correlation(
                node.uuid, node_query, namespace=namespace,
            )
            # One conflict per node is queued; later pairs are fallbacks for a pair that is
            # suppressed or cannot be written.
            # A node absorbed by a merge is gone; its conflict pairs are moot. The scan stops at
            # the merge, so only conflicts found on earlier hits can be in the results.
            results = corr_result.results or []
            if not any(r.action == "merged" for r in results):
                conflict_pairs.extend(
                    (str(r.source_uuid), str(r.target_uuid))
                    for r in results
                    if r.action == "conflict" and r.target_uuid and r.target_uuid != node.uuid
                )
            if corr_result.related > 0 or corr_result.merged > 0:
                logger.info(
                    "Correlation check: node=%s related=%d merged=%d conflicts=%d",
                    node.uuid, corr_result.related, corr_result.merged, corr_result.conflicts,
                )
    except Exception:
        logger.warning("Correlation check failed (best-effort)", exc_info=True)
    # #655: persist conflicts found at write time instead of waiting for consolidation.
    # The fence check sits outside the try, like the steps above, so FenceLost still
    # reaches the worker.
    if conflict_pairs and ctx.lifecycle_service is not None:
        flagged: set[str] = set()
        for source_uuid, target_uuid in conflict_pairs:
            if source_uuid in flagged:
                continue
            _fence_check(ctx)
            try:
                recorded = await ctx.lifecycle_service.record_conflict_pair(source_uuid, target_uuid)
            except Exception:
                logger.warning(
                    "Conflict queue write failed for %s <-> %s (best-effort)",
                    source_uuid, target_uuid, exc_info=True,
                )
                continue
            # updated == 0: one side is gone or protected, so nothing was written.
            if recorded is not None and recorded[1] > 0:
                flagged.add(source_uuid)
                logger.info(
                    "Enrichment conflict queued: %s <-> %s (group=%s)",
                    source_uuid, target_uuid, recorded[0],
                )
    if ctx.lifecycle_service is not None:
        _fence_check(ctx)
        entity_uuids = [node.uuid for node in extracted_nodes]
        freshness_map = ctx.graph_adapter.fetch_node_freshness(entity_uuids)
        episode_content = _compose_ctx_episode_body(ctx)
        stamped_ok = ctx.graph_adapter.update_episode_processing(
            ctx.episode_uuid,
            worker_id=ctx.worker_id,
            stage="rehydrating",
            substage="checking_compressed_nodes",
            progress=85.0,
            steps_total=ctx.processing_steps_total,
            steps_completed=4,
        )
        if not stamped_ok:
            # CF-233: the stamp did not apply. The sibling terminal writes
            # (mark_episode_ready/mark_episode_failed) have the identical bool contract and
            # every caller checks it; these five discarded it, so a worker whose lease had
            # already gone kept running the pipeline -- LLM calls included -- until the
            # terminal write finally refused.
            #
            # Reported, NOT acted on, because False is ambiguous: episode_stamping returns
            # it for lost ownership, for a missing node, AND for a call with no fields to
            # set. Treating it as proof of ownership loss would repeat CF-205 exactly.
            logger.warning(
                "Episode progress stamp did not apply episode_id=%s worker=%s; "
                "the episode is no longer owned by this worker or no longer exists",
                ctx.episode_uuid,
                ctx.worker_id,
            )
        for node_uuid, freshness in freshness_map.items():
            if freshness != FreshnessState.COMPRESSED:
                continue
            rehydrate_started = perf_counter()
            rehydrated = await ctx.lifecycle_service.rehydrate_node(
                node_uuid,
                new_context=episode_content,
                source_node_uuid=node_uuid,
                source_episode_uuid=resolved_episode_uuid,
            )
            rehydrate_duration_ms = int((perf_counter() - rehydrate_started) * 1000)
            record_mcp_event(
                kind="background",
                operation="rehydration",
                payload={
                    "node_uuid": node_uuid,
                    "source_node_uuid": node_uuid,
                    "source_episode_uuid": resolved_episode_uuid,
                    "trigger": "ingestion",
                },
                result={"rehydrated": rehydrated},
                duration_ms=rehydrate_duration_ms,
                success=rehydrated,
            )
    stamped_ok = ctx.graph_adapter.update_episode_processing(
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        stage="finalizing",
        substage="marking_ready",
        progress=95.0,
        steps_total=ctx.processing_steps_total,
        steps_completed=5,
        clear_llm_active=True,
    )
    if not stamped_ok:
        # CF-233: the stamp did not apply. The sibling terminal writes
        # (mark_episode_ready/mark_episode_failed) have the identical bool contract and
        # every caller checks it; these five discarded it, so a worker whose lease had
        # already gone kept running the pipeline -- LLM calls included -- until the
        # terminal write finally refused.
        #
        # Reported, NOT acted on, because False is ambiguous: episode_stamping returns
        # it for lost ownership, for a missing node, AND for a call with no fields to
        # set. Treating it as proof of ownership loss would repeat CF-205 exactly.
        logger.warning(
            "Episode progress stamp did not apply episode_id=%s worker=%s; "
            "the episode is no longer owned by this worker or no longer exists",
            ctx.episode_uuid,
            ctx.worker_id,
        )
    marked_ready = await _mark_ready(
        ctx,
        resolved_episode_uuid=resolved_episode_uuid,
        nodes_touched=stamped.nodes_touched,
        edges_touched=stamped.edges_touched,
        node_uuids=node_uuids,
        edge_uuids=edge_uuids,
        repair_turn_ids=_repair_turn_ids(receipt),
        from_link=from_link,
    )
    if not marked_ready:
        logger.info(
            "Skipping ready finalization after ownership lost episode_id=%s worker=%s",
            ctx.episode_uuid,
            ctx.worker_id,
        )
        # #602: compensation can seal the namespace fence; keep it off the loop.
        await asyncio.to_thread(_compensate, resolved_episode_uuid)
        return
    record_lifecycle_event(
        component="ingest_worker",
        event="episode_ready",
        state="completed",
        episode_uuid=ctx.episode_uuid,
        details={
            "resolved_episode_uuid": resolved_episode_uuid,
            "nodes_touched": stamped.nodes_touched,
            "edges_touched": stamped.edges_touched,
        },
    )
    duration_ms = int((perf_counter() - ctx.started) * 1000)
    record_mcp_event(
        kind="background",
        operation="episode_enrichment",
        payload={
            "episode_uuid": ctx.episode_uuid,
            "processing_attempts": ctx.processing_attempts,
            "queue_depth": ctx.get_queue_depth(),
        },
        result={
            "resolved_episode_uuid": resolved_episode_uuid,
            "nodes_touched": stamped.nodes_touched,
            "edges_touched": stamped.edges_touched,
        },
        duration_ms=duration_ms,
        success=True,
    )
    if duration_ms > ctx.ready_warning_ms:
        logger.warning(
            "Slow background enrichment episode_id=%s duration_ms=%s queue_depth=%s",
            ctx.episode_uuid,
            duration_ms,
            ctx.get_queue_depth(),
        )
