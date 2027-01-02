"""Pipeline step 4 helpers: fenced writes, coverage receipt, and mark-ready paths.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Callable,
)

from menhir.infrastructure.graphiti_candidate_capture import active_candidate_capture
from menhir.infrastructure.graphiti_request_log import active_request_log
from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_observation_store import (
    ObservationIncomplete,
    build_observation,
)
from menhir.infrastructure.graphiti_receipt_fields import (
    CANDIDATE_SCOPE,
    build_coverage_receipt,
    build_receipt_fields,
    capture_unavailable_reason,
    chat_model_name,
    finalize_universe_sha256,
    identifier,
    output_sha256,
    reusable_outcome,
)
from menhir.infrastructure.graphiti_replay_serving import active_replay_context
from menhir.infrastructure.publish_fence import FenceLost
from menhir.infrastructure.send_guard import SEND_CHECK_FAILED, SendRefused
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
    replay_capture_enabled,
)
from menhir.services.enrichment_steps_helpers import claimed_namespace, record_retention_sources


# ---------------------------------------------------------------------------
# Pipeline step 4 — stamp metadata, rehydrate, and finalize
# ---------------------------------------------------------------------------

def _fenced_write(ctx: EnrichmentContext, call: Callable[[Any], Any]) -> Any:
    """G-fenced post-publish write (R2 CF-337): ``call(executor)`` runs in one transaction with
    the claim re-check, so a seal landing after a check cannot precede the write. Without a claim
    fence (legacy paths) ``call(None)`` runs unfenced. Raises ``FenceLost``; callers must not
    catch it."""
    if ctx.claim_fence is None:
        return call(None)
    return ctx.graph_adapter.backend.run_publish_fenced(ctx.claim_fence, ctx.gate_fence, call)


async def _fenced_write_off_loop(ctx: EnrichmentContext, call: Callable[[Any], Any]) -> Any:
    """``_fenced_write`` on a worker thread. Its lock statement can wait on a same-namespace
    publish that holds the fence in an async transaction only this loop can commit, so it
    must never wait on the loop (test_fence_lock_off_event_loop_online)."""
    return await asyncio.to_thread(_fenced_write, ctx, call)


async def _stamp_progress(ctx: EnrichmentContext, **fields: object) -> None:
    """Progress stamp on a worker thread (a graph write must not run on the event loop).

    CF-233: the stamp did not apply when ``update_episode_processing`` returns False. The sibling
    terminal writes (mark_episode_ready/mark_episode_failed) have the identical bool contract and
    every caller checks it; a worker whose lease had already gone kept running the pipeline --
    LLM calls included -- until the terminal write finally refused.

    Reported, NOT acted on, because False is ambiguous: episode_stamping returns it for lost
    ownership, for a missing node, AND for a call with no fields to set. Treating it as proof of
    ownership loss would repeat CF-205 exactly.
    """
    stamped_ok = await asyncio.to_thread(
        ctx.graph_adapter.update_episode_processing,
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        steps_total=ctx.processing_steps_total,
        **fields,
    )
    if not stamped_ok:
        logger.warning(
            "Episode progress stamp did not apply episode_id=%s worker=%s; "
            "the episode is no longer owned by this worker or no longer exists",
            ctx.episode_uuid,
            ctx.worker_id,
        )


def _record_retention_fenced(ctx: EnrichmentContext, entity_uuids: list[str]) -> None:
    """RETENTION_SOURCE edges under the claim fence (R2 CF-337).

    A tenancy ``ValueError`` (missing or out-of-tenant source) raised once the fence is lost is
    that fence loss -- requeue, not an enrichment failure -- so it is re-checked and becomes
    ``FenceLost`` then; otherwise it propagates.
    """
    try:
        _fenced_write(ctx, lambda ex: record_retention_sources(
            ctx.graph_adapter,
            entity_uuids,
            source_episode_uuid=ctx.episode_uuid,
            namespace=claimed_namespace(ctx),
            executor=ex,
        ))
    except ValueError:
        _fence_check(ctx)
        raise


def _fence_check(ctx: EnrichmentContext) -> None:
    """G-fenced read check before a post-publish step that cannot join one transaction.

    No-op for a context without a claim fence (legacy paths). Raises ``FenceLost``; the worker
    requeues on it, so callers must not catch it (``_repair``/anchoring/correlation swallow
    ``Exception``, which is why the check sits before their ``try`` blocks).
    """
    if ctx.claim_fence is not None:
        ctx.graph_adapter.backend.check_publish_fence(ctx.claim_fence, ctx.gate_fence)


def _publish_fence_guard(ctx: EnrichmentContext) -> Callable[[], None] | None:
    """Refuse every send of this episode's text once its claim or gate fence no longer holds.

    None without a claim fence (legacy paths). The refusal's cause is always a ``FenceLost``.
    """
    if ctx.claim_fence is None:
        return None

    def _check() -> None:
        try:
            _fence_check(ctx)
        except FenceLost as exc:
            raise SendRefused(exc.reason) from exc
        except Exception as exc:
            # The worker handles FenceLost, so the real fault is only named here.
            logger.warning("Erase check failed before a send: %s", type(exc).__name__)
            raise SendRefused(SEND_CHECK_FAILED) from FenceLost(SEND_CHECK_FAILED)

    return _check


def _repair_turn_ids(receipt: Any) -> tuple[str, ...]:
    return tuple(str(t) for t in (getattr(receipt, "repair_turn_ids", None) or ()))


def _coverage_receipt(
    ctx: EnrichmentContext, *, outcome: str, reason: str | None, capture_on: bool | None = None
) -> Any:
    """#469 production coverage receipt for the queue node; None if it cannot be built (never blocks
    the write). ``capture_on=None`` reads the capture flag here, so a context without it gets no
    receipt (reads unknown) instead of a failed write."""
    try:
        return build_coverage_receipt(
            capture_on=replay_capture_enabled(ctx) if capture_on is None else capture_on,
            outcome=outcome,
            reason=identifier(reason)[:120] if reason else None,
            settings_sha256=getattr(ctx, "result_settings_sha256", "") or None,
            chat_model=chat_model_name(getattr(ctx, "graphiti_client", None)),
        )
    except (ValueError, AttributeError) as failure:
        logger.debug("coverage receipt not built episode_id=%s error=%s", ctx.episode_uuid, type(failure).__name__)
        return None


async def _mark_ready(
    ctx: EnrichmentContext,
    *,
    resolved_episode_uuid: str,
    nodes_touched: int,
    edges_touched: int,
    node_uuids: list[str],
    edge_uuids: list[str],
    repair_turn_ids: tuple[str, ...] = (),
    from_link: bool = False,
    policy_empty_reason: str | None = None,
) -> bool:
    """READY write. Capture off: the unchanged ``mark_episode_ready`` call.

    Capture on (#469 D0 b): stage the observation first (off the loop), then write READY and the
    twin receipt in one fenced transaction. A fenced READY raises ``FenceLost``; ``not_owner``
    returns False so the caller runs its existing skip path. A staged row whose READY was refused
    is deleted, best effort; see ``_commit_ready``.
    """
    reason_kwargs = {"policy_empty_reason": policy_empty_reason} if policy_empty_reason is not None else {}
    replay = active_replay_context()
    if replay is not None and not (
        getattr(ctx, "claim_fence", None) is not None
        and getattr(ctx, "gate_fence", None) is not None
        and replay_capture_enabled(ctx)
    ):
        # A replay without fences and a capture cannot run point 2, so it must not write READY.
        raise replay.note_divergence("finalize_candidates", "replay_without_capture")
    if not (
        getattr(ctx, "claim_fence", None) is not None
        and getattr(ctx, "gate_fence", None) is not None
        and replay_capture_enabled(ctx)
    ):
        return await asyncio.to_thread(
            ctx.graph_adapter.mark_episode_ready,
            ctx.episode_uuid,
            worker_id=ctx.worker_id,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            claim_started_at=ctx.claimed.get("processing_started_at"),
            coverage=_coverage_receipt(
                ctx,
                outcome=reusable_outcome(node_uuids, edge_uuids, nodes_touched, edges_touched),
                reason=policy_empty_reason,
            ),
            **reason_kwargs,
        )

    capture = None if from_link else active_candidate_capture()
    log = None if from_link else active_request_log()
    namespace = ctx.claim_fence.namespace_key
    reason = capture_unavailable_reason(log, capture)
    if replay is not None and replay.migrate:
        # #469 migration: the same finalize checks as a replay, then the normal staging path below
        # writes the target's own observation and a full receipt (F-B), plus ``migrated_from``.
        _replay_finalize_checks(replay, reason, capture)
    elif replay is not None:
        return await _mark_ready_replayed(
            ctx, replay, reason=reason, capture=capture, log=log,
            resolved_episode_uuid=resolved_episode_uuid, nodes_touched=nodes_touched,
            edges_touched=edges_touched, node_uuids=node_uuids, edge_uuids=edge_uuids,
            policy_empty_reason=policy_empty_reason,
        )
    digest: str | None = None
    if reason is None:
        try:
            observation, vectors, subjects = build_observation(
                log, capture, namespace=namespace, source_episode_uuid=ctx.episode_uuid,
                capture_id=capture.capture_id, repair_turn_ids=repair_turn_ids,
                settings_sha256=getattr(ctx, "result_settings_sha256", ""),
            )
            digest = await asyncio.to_thread(
                observation_store.stage, observation, subjects, vectors, ctx.gate_fence.epoch,
                twin_uuid=resolved_episode_uuid, queue_uuid=ctx.episode_uuid,
            )
        except ObservationIncomplete:
            if replay is not None:  # a migration's output must be a full snapshot
                raise replay.note_divergence("observation", "observation_incomplete") from None
            reason = "observation_incomplete"
    fields = build_receipt_fields(
        outcome=reusable_outcome(node_uuids, edge_uuids, nodes_touched, edges_touched),
        unavailable_reason=reason,
        observation_sha256=digest,
        claimed=ctx.claimed,
        log=log,
        capture=capture,
        output_sha=output_sha256(
            node_uuids, edge_uuids, nodes_touched, edges_touched, policy_empty_reason
        ),
    )
    if replay is not None:
        source = replay.reference or {}
        fields["migrated_from"] = f"{source.get('store_id')}:{source.get('observation_sha256')}"

    def write_ready() -> str:
        return ctx.graph_adapter.mark_episode_ready_with_receipt(
            ctx.episode_uuid,
            worker_id=ctx.worker_id,
            claim_started_at=ctx.claimed.get("processing_started_at"),
            twin_uuid=resolved_episode_uuid,
            namespace=namespace,
            gate_epoch=ctx.gate_fence.epoch,
            capture_id=capture.capture_id if capture is not None else None,
            receipt_fields=fields,
            resolved_episode_uuid=resolved_episode_uuid,
            nodes_touched=nodes_touched,
            edges_touched=edges_touched,
            policy_empty_reason=policy_empty_reason,
            coverage=_coverage_receipt(
                ctx,
                outcome=reusable_outcome(node_uuids, edge_uuids, nodes_touched, edges_touched),
                reason=policy_empty_reason,
                capture_on=True,
            ),
        )

    return await asyncio.to_thread(
        _commit_ready, write_ready, namespace, digest, [*node_uuids, *edge_uuids]
    )


def _commit_ready(
    write_ready: Callable[[], str], namespace: str, digest: str | None, written: list[str]
) -> bool:
    """Write READY, then settle the staged observation by the write's own outcome.

    Runs whole on one worker thread. Cancelling the awaiting task (shutdown) does not stop that
    thread, so only here is the outcome known: deciding in the task deleted observations whose READY
    had committed. The row is deleted only on a refusal (``not_owner`` or ``FenceLost``). Any other
    error leaves the outcome unknown, so the row stays; its staged subjects keep it erasable.
    """
    try:
        committed = write_ready() == "ready"
    except FenceLost:
        _discard_staged(digest)
        raise
    if not committed:
        _discard_staged(digest)
        return False
    if digest is not None:
        try:
            observation_store.add_subjects(namespace, digest, written)
        except Exception as failure:  # noqa: BLE001 - best effort; the source subject already covers the text
            logger.debug("observation subject index failed digest=%s error=%s", digest, type(failure).__name__)
    return True


def _discard_staged(digest: str | None) -> None:
    if digest is None:
        return
    try:
        observation_store.delete(digest)
    except Exception as failure:  # noqa: BLE001 - an unnamed row; erasure still reaches it
        logger.debug("staged observation delete failed digest=%s error=%s", digest, type(failure).__name__)


def _replay_finalize_checks(replay: Any, reason: str | None, capture: Any) -> None:
    """A replay or migration with an incomplete capture diverges; then verification point 2."""
    if reason is not None:
        if reason.startswith("request_log"):
            raise replay.note_divergence("chat_requests", reason)
        if reason.startswith("embed_log"):
            raise replay.note_divergence("embed_requests", reason)
        raise replay.note_divergence("candidates", reason)
    replay.check_universe(
        "finalize", finalize_universe_sha256(capture), CANDIDATE_SCOPE, None
    )


async def _mark_ready_replayed(
    ctx: EnrichmentContext,
    replay: Any,
    *,
    reason: str | None,
    capture: Any,
    log: Any,
    resolved_episode_uuid: str,
    nodes_touched: int,
    edges_touched: int,
    node_uuids: list[str],
    edge_uuids: list[str],
    policy_empty_reason: str | None,
) -> bool:
    """READY under a ReplayContext: verification point 2, then a REFERENCE receipt (no staging)."""
    _replay_finalize_checks(replay, reason, capture)
    reference = replay.reference or {}
    fields = build_receipt_fields(
        outcome=reusable_outcome(node_uuids, edge_uuids, nodes_touched, edges_touched),
        unavailable_reason=None,
        observation_sha256=reference.get("observation_sha256"),
        claimed=ctx.claimed,
        log=log,
        capture=capture,
        output_sha=output_sha256(
            node_uuids, edge_uuids, nodes_touched, edges_touched, policy_empty_reason
        ),
    )
    fields["observation_store_id"] = reference.get("store_id")
    fields["replayed_from"] = reference.get("replayed_from")
    result = await asyncio.to_thread(
        ctx.graph_adapter.mark_episode_ready_with_receipt,
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        claim_started_at=ctx.claimed.get("processing_started_at"),
        twin_uuid=resolved_episode_uuid,
        namespace=ctx.claim_fence.namespace_key,
        gate_epoch=ctx.gate_fence.epoch,
        capture_id=capture.capture_id,
        receipt_fields=fields,
        resolved_episode_uuid=resolved_episode_uuid,
        nodes_touched=nodes_touched,
        edges_touched=edges_touched,
        policy_empty_reason=policy_empty_reason,
        coverage=_coverage_receipt(
            ctx,
            outcome=reusable_outcome(node_uuids, edge_uuids, nodes_touched, edges_touched),
            reason=policy_empty_reason,
            capture_on=True,
        ),
    )
    return result == "ready"
