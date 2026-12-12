"""Extracted enrichment pipeline step functions.

Each function implements one stage of the background enrichment pipeline.
They accept an ``EnrichmentContext`` dataclass (or explicit parameters for
dual-path helpers) so they are independently testable outside of IngestService.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import traceback
from dataclasses import dataclass, replace
from types import SimpleNamespace
from datetime import datetime, timezone
from hashlib import sha256
from time import perf_counter
from typing import Any, Callable

from menhir.services.scheduler_protocols import LifecycleServiceProtocol

from menhir.domain.models import FreshnessState
from menhir.domain.self_identity import (
    SelfEvidenceKind,
    SelfIdentityContext,
    SelfSubjectEndpointEnvelope,
    inferred_subject_endpoint_for_claim,
    normalize_logical_namespace,
    self_context_for_pending_episode,
    self_subject_endpoint_for_claim,
)
from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.self_binding import (
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
    resolve_bind_mode,
    resolve_inferred_mode,
)
from menhir.domain.secret_scrub import embed_input_text, non_refusing_policy, prepare_memory_text
from menhir.domain.turn_role import resolve_turn_role
from menhir.domain.utils import source_confidence_for
from menhir.infrastructure import GraphitiClient, MemoryGraphAdapter
from menhir.infrastructure.evidence_publication_intents import (
    EvidencePublicationIntentRepository,
    PublicationDispatchSuppressed,
)
from menhir.infrastructure.episode_lifecycle import twin_link_completed
from menhir.config.settings_helpers import parse_bool_env
from menhir.infrastructure.graphiti_candidate_capture import (
    CandidateCapture,
    active_candidate_capture,
    bound_candidate_capture,
    mark_capture_incomplete,
)
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    active_request_log,
    capture_graphiti_requests,
)
from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_observation_store import ObservationIncomplete, build_observation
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
from menhir.infrastructure.publish_fence import (
    LINK_OUTCOME_COLLAPSED,
    LINK_OUTCOME_EMPTY,
    LINK_OUTCOME_EXTRACTED,
    LINK_OUTCOME_POLICY_EMPTY,
    ClaimFence,
    FenceLost,
    GateFence,
    MenhirPublishFence,
)
from menhir.infrastructure.telemetry import (
    record_failure_event,
    record_lifecycle_event,
    record_mcp_event,
    record_memory_revision,
)
from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX, strip_synthetic_prefix
from menhir.infrastructure.openai_rate_limit import (
    await_with_backoff_aware_timeout,
    quota_exhausted_error,
)
from menhir.infrastructure.graphiti_extraction_policy import (
    begin_extraction_receipt,
    policy_empty_reason,
    clear_extraction_receipt,
    get_extraction_receipt,
)
from menhir.services.embedding_identity import comparable_model, embedder_model_name
from menhir.services.enrichment_failures import (
    classify_enrichment_failure,
    is_graphiti_output_parse_error,
    persisted_failure_text,
)
from menhir.services.ingest_gate import IngestGate
from menhir.services.ingest_limits import CHARS_PER_ESTIMATED_TOKEN, MAX_DIFF_CHARS

logger = logging.getLogger(__name__)


class CombinedExtractionCollapsedError(RuntimeError):
    """Raised when combined extraction produced a non-empty payload but persisted nothing.

    Distinguishes a genuine empty extraction ("ok thanks" — no memorable content) from
    a collapse where the LLM DID extract entities/edges but Graphiti's resolution dropped
    them all (dangling endpoints, orphan pruning, malformed rows). The message carries the
    substring ``combined_extraction_collapsed`` so ``classify_enrichment_failure`` routes
    it to the retryable path instead of masking it as an empty-extraction success.
    """


# ---------------------------------------------------------------------------
# Context object — carries per-episode state + adapters into step functions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EnrichmentContext:
    """Immutable bag of per-episode state and adapters passed to pipeline steps."""

    # Per-episode state
    episode_uuid: str
    claimed: dict[str, object]
    started: float
    processing_attempts: int
    # Identity
    worker_id: str
    # Adapters
    graph_adapter: MemoryGraphAdapter
    graphiti_client: GraphitiClient
    lifecycle_service: LifecycleServiceProtocol | None
    llm: Any | None
    # Synchronization — bounded concurrency + per-namespace serialization
    ingest_gate: IngestGate
    # Config
    processing_steps_total: int
    settings_record_revisions: bool
    ready_warning_ms: int
    graphiti_add_episode_timeout_s: float
    graphiti_episode_max_estimated_tokens: int
    # Callback
    get_queue_depth: Callable[[], int]
    # Optional, activation-gated publication protocol.  No runtime/bootstrap path constructs this
    # repository yet because the managed tombstone HMAC key ring and created-only Graphiti artifact
    # manifest do not exist.  Tests and a future explicit activation hook can inject it without
    # changing the extraction API; absence preserves the currently deployed path.
    evidence_publication_intents: EvidencePublicationIntentRepository | None = None
    #: Canonical-self binding rollout: "off" (default), "observe" or "enforce". Defaulted so every
    #: construction site predating this field keeps pre-change behavior.
    canonical_self_binding_mode: str = "off"
    #: Two-tier self identity rollout (agent-inferred node): "off" (default), "observe" or "enforce".
    inferred_self_mode: str = "off"
    #: Source-memory lane: embed the episode content at ingest. On by default since #168 freeze;
    #: kept as a per-context knob.
    source_memories_enabled: bool = True
    #: The claim this worker holds (owner, claim instant, fence key, reserved twin uuid). None only for
    #: callers that predate publish protocol 2 (legacy ingest paths, tests); no fence runs then.
    claim_fence: ClaimFence | None = None
    #: The namespace erasure epoch read right after gate entry; set by the gate-entering step.
    gate_fence: GateFence | None = None
    #: #469 replay capture. ``None`` reads ``MENHIR_GRAPHITI_REPLAY_CAPTURE`` (default off).
    graphiti_replay_capture: bool | None = None
    #: #469 migration: fingerprint of the result-affecting settings (``config.result_settings``);
    #: empty when the caller did not configure one.
    result_settings_sha256: str = ""


def replay_capture_enabled(ctx: EnrichmentContext) -> bool:
    """Whether this episode's replay unit runs under a candidate-universe capture."""
    if ctx.graphiti_replay_capture is not None:
        return bool(ctx.graphiti_replay_capture)
    return parse_bool_env(os.getenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "false"))


# ---------------------------------------------------------------------------
# Pure helpers (no ctx needed)
# ---------------------------------------------------------------------------

def failure_details_from_exception(exc: Exception) -> dict[str, object]:
    """Extract optional structured diagnostics carried on enrichment exceptions."""

    details = getattr(exc, "menhir_failure_details", None)
    if isinstance(details, dict):
        return dict(details)
    return {}


def record_retention_sources(
    graph_adapter: Any,
    node_uuids: list[str],
    *,
    source_episode_uuid: str,
    namespace: str,
    executor: Any = None,
) -> None:
    """Record source provenance without copying the source's mutable flag state."""

    graph_adapter.record_retention_sources(
        source_episode_uuid=source_episode_uuid,
        entity_uuids=node_uuids,
        namespace=namespace,
        **_executor_kw(executor),
    )


def _executor_kw(executor: Any) -> dict[str, Any]:
    """``executor=`` only when fenced, so adapters predating CF-337 keep their signature."""
    return {} if executor is None else {"executor": executor}


def compose_episode_body(claimed: dict[str, object], max_estimated_tokens: int | None = None) -> str:
    """Build the episode body sent to Graphiti, appending any attached diff.

    With ``max_estimated_tokens`` the diff is truncated (or dropped) so the composed body fits the
    preflight budget, so an episode intake accepted is never parked only because of its diff.
    Production callers must pass the budget; test_every_production_compose_call_passes_the_preflight_budget
    enforces it.
    """

    content = str(claimed.get("content") or "")
    diff = claimed.get("diff")
    if not diff:
        return prepare_memory_text(content, policy=non_refusing_policy())
    diff_text = str(diff).strip()
    if not diff_text:
        return prepare_memory_text(content, policy=non_refusing_policy())
    header = f"{content}\n\n--- git diff ---\n"
    marker = "\n... [diff truncated]"
    keep = MAX_DIFF_CHARS
    if max_estimated_tokens is not None and max_estimated_tokens > 0:
        keep = min(keep, CHARS_PER_ESTIMATED_TOKEN * max_estimated_tokens - len(header) - len(marker))
        if keep <= 0:
            return prepare_memory_text(content, policy=non_refusing_policy())
    if len(diff_text) > keep:
        diff_text = diff_text[:keep] + marker
    return prepare_memory_text(f"{header}{diff_text}", policy=non_refusing_policy())


def _compose_ctx_episode_body(ctx: EnrichmentContext) -> str:
    return compose_episode_body(ctx.claimed, ctx.graphiti_episode_max_estimated_tokens)


def coerce_reference_time(value: object | None) -> datetime:
    """Convert stored graph timestamps to a timezone-aware Python datetime.

    `None` is the EXPECTED default: a live turn has no `occurred_at` and "now" is the correct world
    time for it. A NON-None value that is not a datetime is different -- a caller supplied a time and
    it is being discarded, so the episode will be stamped with ingestion time instead of when it
    actually happened. That must be loud.

    Silence here cost a corpus. On 2026-07-02 archolith-bench recorded that menhir "does NOT backdate
    a fresh benchmark ingest" and shipped a backfill script rather than a fix; the scalar-ku corpus
    built on 2026-07-22 landed with 1707 of 2862 episodes (62%) carrying ingestion time as `valid_at`.
    Supersession orders by `valid_at`, so "which value is current" was decided by ingest order for
    most of that corpus -- and nothing anywhere logged above DEBUG while it happened.
    """

    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if value is not None:
        logger.warning(
            "reference_time %r (%s) is not a datetime; stamping this episode with ingestion time. "
            "Backdated history will supersede in the WRONG order.",
            value, type(value).__name__,
        )
    # #469: under capture the wall clock is a hidden input. A claim with no recorded time
    # (neither reference_time nor queued_at) is unavailable, so the capture cannot be complete.
    mark_capture_incomplete("no_reference_time" if value is None else "reference_time_not_datetime")
    return datetime.now(timezone.utc)


def estimate_episode_tokens(episode_body: str) -> int:
    """Estimate prompt tokens conservatively from raw text length."""

    rendered = str(episode_body or "")
    if not rendered:
        return 0
    return max(1, (len(rendered) + CHARS_PER_ESTIMATED_TOKEN - 1) // CHARS_PER_ESTIMATED_TOKEN)


def build_episode_preflight_rejection(
    episode_body: str,
    max_estimated_tokens: int,
) -> dict[str, int | str] | None:
    """Return a synthetic terminal error when the raw episode is obviously too large.

    Takes explicit params (not ctx) because the legacy ``ingest_episode()``
    path also calls this function.
    """

    limit = max(0, int(max_estimated_tokens))
    if limit == 0:
        return None

    rendered = str(episode_body or "")
    char_count = len(rendered)
    estimated_tokens = estimate_episode_tokens(rendered)
    if estimated_tokens <= limit:
        return None

    return {
        "code": "episode_preflight_too_large",
        "error": (
            "episode_preflight_too_large "
            f"estimated_tokens={estimated_tokens} limit={limit} chars={char_count}"
        ),
        "estimated_tokens": estimated_tokens,
        "limit": limit,
        "char_count": char_count,
    }


def _compensate_if_erased(ctx: EnrichmentContext, resolved_episode_uuid: str) -> None:
    """Erase the Graphiti twin when the queue node was erased mid-enrichment."""
    try:
        erased = getattr(ctx.graph_adapter, "episode_erased_by_user", None)
        if erased is None or not erased(ctx.episode_uuid):
            return
        from menhir.services.erasure_compensation import compensate_erased_enrichment

        compensate_erased_enrichment(
            ctx.graph_adapter, ctx.episode_uuid, str(resolved_episode_uuid)
        )
    except Exception:
        logger.warning(
            "Erasure compensation check failed episode_id=%s", ctx.episode_uuid, exc_info=True
        )


def _receipt_self_bound(receipt: Any) -> bool:
    """Whether this extraction's receipt bound a self tier (explicit or inferred)."""
    return bool(
        receipt is not None
        and (
            getattr(getattr(receipt, "self_bind_result", None), "bound", False)
            or getattr(getattr(receipt, "inferred_bind_result", None), "bound", False)
        )
    )


def _receipt_raw_nonempty(receipt: Any, episode_key: str) -> bool:
    """Whether the receipt is for this episode and the LLM returned raw entities or edges."""
    return bool(
        receipt is not None
        and receipt.episode_key == episode_key
        and (receipt.raw_entity_count > 0 or receipt.raw_edge_count > 0)
    )


def link_extraction_outcome(
    receipt: Any, episode_key: str, *, persisted: bool
) -> dict[str, Any]:
    """The outcome a publish records with its twin link (#905), decided like ``stamp_and_finalize``.

    ``persisted``: the publish wrote entity nodes or edges. Otherwise a receipt for this episode
    with raw content is policy-empty or a collapse; anything else is a plain empty extraction.
    ``self_bound`` records that this extraction bound a self tier, for finalize-from-link.
    """
    self_bound = _receipt_self_bound(receipt)
    reason = None
    if persisted:
        outcome = LINK_OUTCOME_EXTRACTED
    elif _receipt_raw_nonempty(receipt, episode_key):
        reason = policy_empty_reason(receipt)
        outcome = LINK_OUTCOME_POLICY_EMPTY if reason is not None else LINK_OUTCOME_COLLAPSED
    else:
        outcome = LINK_OUTCOME_EMPTY
    return {"outcome": outcome, "policy_empty_reason": reason, "self_bound": self_bound}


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
        clear_ctx = ctx
        if ctx.claim_fence is not None:
            # The twin delete runs gated: an erase in flight (erasing_ops) or one that completed
            # since this read moves the epoch, and the fence refuses the delete with FenceLost.
            gate = await asyncio.to_thread(
                ctx.graph_adapter.backend.read_gate_fence, ctx.claim_fence.namespace_key
            )
            clear_ctx = replace(ctx, gate_fence=gate)
        cleared = await _fenced_write_off_loop(
            clear_ctx,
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

    namespace = str(ctx.claimed.get("namespace") or "default")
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
        episodic_edges=[],
        self_bound=bool(artifact.get("self_bound")),
        policy_empty_reason=artifact.get("policy_empty_reason"),
    )
    async with ctx.ingest_gate.acquire(group_id):
        if ctx.claim_fence is not None:
            gate = await asyncio.to_thread(
                ctx.graph_adapter.backend.read_gate_fence, ctx.claim_fence.namespace_key
            )
            ctx = replace(ctx, gate_fence=gate)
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

        failed = ctx.graph_adapter.mark_episode_failed(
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

    namespace = str(ctx.claimed.get("namespace") or "default")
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

    stamped_ok = ctx.graph_adapter.update_episode_processing(
        ctx.episode_uuid,
        worker_id=ctx.worker_id,
        stage="graphiti_extracting",
        substage="awaiting_graphiti_response",
        progress=20.0,
        steps_total=ctx.processing_steps_total,
        steps_completed=1,
        llm_active_task="memory: graphiti add_episode",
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
                repair_namespace = normalize_logical_namespace(ctx.claimed.get("namespace"))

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
        try:
            embedding = await await_with_backoff_aware_timeout(
                ctx.graphiti_client.embed_query(content),
                timeout_s=_SOURCE_MEMORY_EMBED_TIMEOUT_S,
            )
        except TimeoutError:
            logger.info("Retrying timed-out source-memory embedding episode_id=%s", ctx.episode_uuid)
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
    except Exception as exc:  # never fail, delay, or requeue enrichment for this lane
        logger.warning(
            "Source-memory episode embedding skipped episode_id=%s: %s: %s",
            ctx.episode_uuid,
            exc.__class__.__name__,
            exc,
        )


# ---------------------------------------------------------------------------
# Edge fact repair — best-effort LLM rewrite of synthetic facts
# ---------------------------------------------------------------------------

async def _repair_synthetic_edge_facts(
    ctx: EnrichmentContext,
    extracted_edges: list[Any],
    episode_content: str,
) -> None:
    """Best-effort LLM repair of edges with synthetic facts.

    Identifies edges whose ``fact`` starts with the synthetic prefix,
    calls the LLM to produce a proper fact, and writes the result back
    to Neo4j with provenance tracking.
    """
    if not extracted_edges:
        return

    synthetic_edges: list[tuple[int, Any]] = []
    for i, edge in enumerate(extracted_edges):
        fact = getattr(edge, "fact", "") or ""
        if fact.startswith(SYNTHETIC_FACT_PREFIX):
            synthetic_edges.append((i, edge))

    if not synthetic_edges:
        # All facts are original — stamp provenance for all edges
        updates = []
        for e in extracted_edges:
            uuid = getattr(e, "uuid", None)
            fact = getattr(e, "fact", None)
            if uuid and fact:
                updates.append({"uuid": uuid, "fact": fact, "fact_source": "original"})
        if updates:
            ctx.graph_adapter.update_edge_facts(updates)
        return
    if ctx.llm is None:
        return

    # Build stubs for LLM repair
    stubs: list[dict[str, str]] = []
    for _, edge in synthetic_edges:
        stubs.append({
            "source": getattr(edge, "name", "").split(" -> ")[0] if " -> " in getattr(edge, "name", "") else str(getattr(edge, "source_node_uuid", "")),
            "target": getattr(edge, "name", "").split(" -> ")[-1] if " -> " in getattr(edge, "name", "") else str(getattr(edge, "target_node_uuid", "")),
            "relation": getattr(edge, "name", "") or "related_to",
        })

    try:
        repaired = await ctx.llm.repair_edge_facts(episode_content, stubs)
    except Exception:
        logger.debug("Edge fact repair LLM call failed", exc_info=True)
        repaired = [None] * len(synthetic_edges)

    # Build bulk update list
    updates: list[dict[str, str]] = []
    synthetic_idx_set = {i for i, _ in synthetic_edges}
    for idx, edge in enumerate(extracted_edges):
        uuid = getattr(edge, "uuid", None)
        fact = getattr(edge, "fact", None)
        if uuid and fact and idx not in synthetic_idx_set:
            updates.append({"uuid": uuid, "fact": fact, "fact_source": "original"})

    for j, (_, edge) in enumerate(synthetic_edges):
        uuid = getattr(edge, "uuid", None)
        if not uuid:
            continue
        repaired_fact = repaired[j] if j < len(repaired) else None
        # CF-78: between the model returning a string and that string becoming a stored edge fact
        # there used to be exactly one check -- `if repaired_fact:`. The input to that model is
        # untrusted episode content, and the output is persisted into a graph recall renders
        # verbatim into an operator's agent context (CF-39). Truthiness is not validation.
        #
        # `fact_source` is what decides how hard to look. That field was written at five sites and
        # read at none, which made it a provenance marker that recorded a distinction nothing
        # honoured; branching on it here is the first consumer. An `original` fact came from the
        # extractor and keeps its existing treatment. An `llm_repaired` one is model prose about
        # attacker-influenced text and is held to the stricter bar.
        if repaired_fact and _is_admissible_repaired_fact(repaired_fact):
            updates.append({"uuid": uuid, "fact": repaired_fact, "fact_source": "llm_repaired"})
        else:
            updates.append({
                "uuid": uuid,
                "fact": strip_synthetic_prefix(getattr(edge, "fact", "") or ""),
                "fact_source": "synthetic_fallback",
            })

    if updates:
        ctx.graph_adapter.update_edge_facts(updates)

    # #878: count what was written, so a rejected model answer counts as a fallback.
    repaired_count = sum(1 for u in updates if u["fact_source"] == "llm_repaired")
    fallback_count = sum(1 for u in updates if u["fact_source"] == "synthetic_fallback")
    logger.info(
        "Edge fact repair episode_id=%s: %d synthetic, %d repaired, %d fallback",
        ctx.episode_uuid,
        len(synthetic_edges),
        repaired_count,
        fallback_count,
    )


# ---------------------------------------------------------------------------
# Structural anchoring (best-effort, non-fatal)
# ---------------------------------------------------------------------------

#: An edge fact is a short declarative sentence about two entities. These are the bounds a real
#: one stays inside; anything outside them is not a fact this pipeline produced.
_MAX_REPAIRED_FACT_CHARS = 500
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _is_admissible_repaired_fact(candidate: object) -> bool:
    """Whether a model-repaired edge fact may be persisted (CF-78).

    Deliberately a SHAPE check, not a semantic one. The register's ideal -- verify the fact is
    supported by the source span -- is a grounding test, and CF-17 is the standing record of how
    badly a naive grounding test goes: token overlap admitted every single-word contradiction of
    its source, and the substring replacement admitted quotation, attribution and conditionals as
    assertions. Shipping a second one of those here, to guard a lower-severity path, would be
    repeating a mistake this codebase has already made twice and written down.

    So: bound what can be said, and leave what it means to the pipeline that already judges it.

    - a length bound, because an edge fact is a sentence and anything at 500+ characters is a
      payload wearing a sentence's clothes;
    - no control characters or line breaks, which are what let stored text stop being one field
      and start looking like structure when it is rendered into a later prompt or an agent's
      context (CF-39 is that delivery site, and it is confirmed);
    - non-empty after stripping, which the old truthiness check nearly covered and did not, since
      a whitespace-only string is truthy.

    What this does NOT do is check that the fact is true, or that the model was not steered into
    writing it. A short, clean, well-formed lie passes. That is the honest boundary of a shape
    check and the reason `fact_source` still marks these as `llm_repaired`.
    """
    if not isinstance(candidate, str):
        return False
    text = candidate.strip()
    if not text or len(text) > _MAX_REPAIRED_FACT_CHARS:
        return False
    if "\n" in candidate or "\r" in candidate:
        return False
    return not _CONTROL_CHARS_RE.search(candidate)


def _anchor_to_structural_entities(
    ctx: EnrichmentContext,
    extracted_node_uuids: list[str],
    episode_body: str,
) -> dict[str, int]:
    """Best-effort structural anchoring with narrative/diff provenance.

    Creates ANCHORED_TO edges from extracted semantic entities to structural
    file entities referenced in the episode body. Narrative-mentioned files
    get weight 1.0; diff-only files get weight 0.3.
    """
    from menhir.infrastructure.structural_anchoring import (
        MAX_ANCHOR_EDGES_PER_EPISODE,
        extract_diff_file_paths,
        extract_file_paths,
        resolve_file_reference,
        split_narrative_and_diff,
    )

    counts: dict[str, int] = {"narrative": 0, "diff": 0}

    if not extracted_node_uuids:
        return counts

    try:
        narrative, diff = split_narrative_and_diff(episode_body)

        sources = (
            ("narrative", extract_file_paths(narrative), 1.0),
            ("diff", extract_diff_file_paths(diff), 0.3),
        )
        if not any(paths for _, paths, _ in sources):
            return counts
        projects = ctx.graph_adapter.list_structure_projects()
        # Only live projects: entities left behind by a deleted project must not make a file ambiguous.
        live = sorted({str(entry["name"]) for entry in projects if entry.get("name")})
        resolved = [
            (source, weight, [ref for ref in (resolve_file_reference(p, projects) for p in paths) if ref])
            for source, paths, weight in sources
        ]
        # Episodes carry no project, so absolute paths under an indexed root are the only evidence
        # of one; relative and bare references in the same episode are resolved within those projects.
        mentioned = sorted({project for _, _, refs in resolved for project, _ in refs if project})
        default_scope = tuple(mentioned or live)

        remaining = MAX_ANCHOR_EDGES_PER_EPISODE
        seen: set[tuple[tuple[str, ...], str]] = set()
        for source, weight, refs in resolved:
            by_scope: dict[tuple[str, ...], list[str]] = {}
            for project, relative in refs:
                scope = (project,) if project else default_scope
                if not scope or (scope, relative) in seen:
                    continue
                seen.add((scope, relative))
                by_scope.setdefault(scope, []).append(relative)

            for scope, relative_paths in by_scope.items():
                if remaining <= 0:
                    break
                linked = ctx.graph_adapter.anchor_semantic_to_structural(
                    extracted_node_uuids,
                    relative_paths,
                    anchor_source=f"{source}_path",
                    weight=weight,
                    project_filter=list(scope),
                    max_edges=remaining,
                )
                remaining -= linked
                counts[source] += linked
        if remaining <= 0:
            logger.info("Structural anchor budget exhausted for episode=%s", ctx.episode_uuid)

        total = counts["narrative"] + counts["diff"]
        if total > 0:
            logger.info(
                "Structural anchoring created %d edges (narrative=%d, diff=%d) episode=%s",
                total, counts["narrative"], counts["diff"], ctx.episode_uuid,
            )
    except GraphOperationNotImplemented:
        raise
    except Exception:
        logger.debug("Structural anchoring failed (non-fatal) episode=%s", ctx.episode_uuid, exc_info=True)

    return counts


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
            namespace=str(ctx.claimed.get("namespace") or "default"),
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
    except (ValueError, AttributeError):
        logger.debug("coverage receipt not built episode_id=%s", ctx.episode_uuid, exc_info=True)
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
    returns False so the caller runs its existing skip path. A staged row whose READY did not
    commit is deleted, best effort.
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
        return ctx.graph_adapter.mark_episode_ready(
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
    committed = False
    try:
        result = await asyncio.to_thread(
            ctx.graph_adapter.mark_episode_ready_with_receipt,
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
        committed = result == "ready"
    finally:
        if digest is not None and not committed:
            try:
                await asyncio.to_thread(observation_store.delete, digest)
            except Exception:  # noqa: BLE001 - the sweep reclaims it
                logger.debug("staged observation delete failed digest=%s", digest, exc_info=True)
    if committed and digest is not None:
        try:
            await asyncio.to_thread(
                observation_store.add_subjects, namespace, digest, [*node_uuids, *edge_uuids]
            )
        except Exception:  # noqa: BLE001 - best effort; the source subject already covers the text
            logger.debug("observation subject index failed digest=%s", digest, exc_info=True)
    return committed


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
    failed = ctx.graph_adapter.mark_episode_failed(
        ctx.episode_uuid,
        persisted_failure_text(exc),
        worker_id=ctx.worker_id,
        transient_requeue=classification == "retryable",
        claim_started_at=ctx.claimed.get("processing_started_at"),
        coverage=_coverage_receipt(
            ctx,
            outcome="failed",
            reason=error_type,
        ),
    )
    if not failed:
        logger.info(
            "Skipping failed finalization after ownership lost episode_id=%s worker=%s error=%s",
            ctx.episode_uuid,
            ctx.worker_id,
            exc,
        )
        return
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
        details={"error_type": type(exc).__name__, "error": str(exc)},
    )
    record_mcp_event(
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
    )
    logger.exception("Background enrichment failed episode_id=%s", ctx.episode_uuid)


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
