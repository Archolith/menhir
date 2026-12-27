"""Recall entry point and the ranked-recall coordinator.

Part of menhir.services.recall_pipeline; re-exported by that facade.
"""

from __future__ import annotations

from menhir.services.recall_pipeline_core import (
    _NO_PROVENANCE_TYPES,
    _PROGRAMMING_ERRORS,
    _STALE_ANCHOR_ROW_CAP,
    _STALE_LEAD_ATTR_LIMIT,
    _LaneSnapshot,
    _asof_candidate_uuid,
    _cut_keeping,
    _expiry_candidate_uuid,
    _inferred_self_on,
    _lane_injected_first,
    _listed_approximate,
    _observation_dedup_skip_ids,
    _projection_is_recall_eligible,
    _protected_leads,
    _relevance_ordered_slots,
    _verdict_candidate_uuid,
    logger,
)
from menhir.services.recall_pipeline_history import _drop_counted_occurrence_observations, _memory_admitted
from menhir.services.recall_pipeline_notes import _count_unavailable_note, embed_breaker_note
from menhir.services.recall_pipeline_sources import _build_source_memories
from menhir.services.recall_same_slot_evidence import SameSlotEvidence

import asyncio
import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from time import perf_counter
from typing import Any

from menhir.domain.assertion_operations import (
    approximates_value,
    is_counting_occurrence,
    is_value_claim,
)
from menhir.domain.count_anchor_hint import count_anchor_hint
from menhir.domain.count_match import match_slot_row
from menhir.domain.models import FreshnessState, NodeScope
from menhir.domain.namespace import legacy_scalar_read_scope, optional_recall_namespace, recall_group_ids
from menhir.domain.query_privacy import query_ref, withheld_exc_info
from menhir.domain import scalar_view_suppression
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.domain.self_identity import inferred_self_uuid_for_namespace
from menhir.domain.recall_provenance import derive_recall_provenance
from menhir.domain.scalar_view_freshness import (
    ObservationTime,
    effective_evidence_time,
)
from menhir.domain.stale_lead import DEMOTABLE_VALUE_KINDS, RelatedEvidencePage
from menhir.domain.recall import (
    MAX_EXPLICIT_RECALL_RESULTS,
    CandidateData,
    QueryPreset,
    RecallResult,
    WardenExecutionStatus,
    RetrievalScoreKind,
    ScalarAuthorityContributor,
    NewerApproximateValue,
    ScalarAuthorityVerdict,
    parse_verifier_evidence,
)
from menhir.domain.oracles import OracleResult, QueryContext
from menhir.domain.temporal import TemporalRole, temporal_fact_metadata, temporal_role
from menhir.domain.temporal_intent import capture_recall_temporal
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.retrieval_tuning import (
    RANKER_ORACLE_COMBINED,
    RANKER_ORACLE_ONLY,
    CandidateSource,
    KeywordOnlyEntityHits,
    RetrievalTuningConfig,
)
from menhir.domain.retrieval_trace_models import (
    FacetReaderUnavailableTrace,
    FacetShadowTrace,
    RetrievalTrace,
    ScoringTrace,
    ViewReachability,
)
from menhir.infrastructure.graphiti_client import _circuit_open_cause
from menhir.services.cross_encoder_rerank import order_by_rerank, retry_model_fetch_if_due, warn_once
from menhir.services.ranking_explain import build_ranking_rows
from menhir.services.rerank_oracle import CrossEncoderRerankOracle, logits_of, rerank_candidate
from menhir.services.hybrid_retrieval import FusionLane, weighted_rrf_multi

from menhir.infrastructure.telemetry import record_mcp_event
from menhir.domain.utils import days_ago
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,  # noqa: F401  (re-export pinned by test_cf60_scoring_constants_owned_by_domain)
    MIN_SIMILARITY_THRESHOLD,
)
from menhir.services.stale_labeling import (
    label_stale_anchors,
    newest_row_per_file,
    with_verification,
)


from menhir.services.recall_policies import label_and_collapse_self_tiers
from menhir.services.value_change_labels import label_recall
from menhir.services.recall_policies import (
    FILE_LINKED_BASELINE_SIMILARITY,
    PENDING_ENTITY_SIMILARITY,
    _authority_contributors,
    _build_temporal_facts,
    _query_wants_history,
    _render_scalar_history_content,
    _scalar_history_evidence_days_ago,
    _scalar_history_has_occurrences,
    _scalar_history_records_change,
    _select_candidate_content,
)


@dataclass(frozen=True)
class _ProfileResult:
    """One ranked result paired with its candidate metadata, as entity-profile recall reads it."""

    uuid: str
    memory_type: str
    metadata: dict[str, Any]


def _facet_shadow_from_active(
    active: FacetShadowTrace, pool: list[str], extra: FacetShadowTrace | None = None,
) -> FacetShadowTrace:
    """Rank an observe-only view of a shared prefetch plus any distinct shadow-only rows."""
    if isinstance(active, FacetReaderUnavailableTrace) or isinstance(extra, FacetReaderUnavailableTrace):
        return FacetReaderUnavailableTrace(
            pool=len(pool), candidates=0, query_facets=active.query_facets, rows=[],
            note="observe-only: no facet graph reader on the graph adapter; facet shadow skipped.",
        )
    eligible = set(pool)
    eligible_rows = [row for row in active.rows if row.candidate_id in eligible]
    if extra is not None:
        eligible_rows.extend(extra.rows)
    eligible_rows.sort(key=lambda row: (-row.score, row.candidate_id))
    rows = [replace(row, rank=i) for i, row in enumerate(eligible_rows, start=1)]
    return replace(
        active, pool=len(pool), candidates=len(rows), rows=rows,
        note="observe-only: FACET candidate generation over the recall pool by facet "
        "overlap + meet-point convergence; scope/stale discipline deferred to the "
        "warden chain. Results unchanged.",
    )


async def run_recall(service: Any, query: str, **kwargs: Any) -> RecallResult:
    """Drain owned async lane tasks before returning; running executor threads may finish later."""
    owned: list[asyncio.Task[Any]] = []
    try:
        # #577: the credential scrub runs on every return path and ignores tuning flags.
        from menhir.domain.recall_secret_guard import scrub_recall_result

        result = await _run_recall(service, query, owned_tasks=owned, **kwargs)
        # The detector is synchronous CPU work; keep it off the event loop.
        return await asyncio.to_thread(scrub_recall_result, result)
    finally:
        for task in owned:
            if not task.done():
                task.cancel()
        if owned:
            # Drain cancellation (and retrieve any finished lane's exception) before
            # returning control. Do not replace the recall failure with a lane failure.
            await asyncio.gather(*owned, return_exceptions=True)



def _empty_candidate_trace(
    *,
    enabled: bool,
    query: str,
    preset: QueryPreset,
    started_at: float,
    phases: dict[str, int],
    facet_active: FacetShadowTrace | None,
    rank_shadow_warning: str | None,
) -> RetrievalTrace | None:
    if not enabled:
        return None
    total_ms = int((perf_counter() - started_at) * 1000)
    return RetrievalTrace(
        query=query,
        preset=preset.value,
        total_ms=total_ms,
        phases={**phases, "total": total_ms},
        candidates=[],
        facet_active=facet_active,
        rank_shadow_warning=rank_shadow_warning,
    )


async def _run_recall(
    service: Any,
    query: str,
    *,
    preset: QueryPreset = QueryPreset.KNOWLEDGE,
    limit: int = 10,
    limit_is_explicit: bool = False,
    candidate_k: int = 50,
    include_session: bool = False,
    session_id: str | None = None,
    include_superseded: bool = False,
    wait_for_pending: bool = False,
    pending_wait_timeout_s: float = 3.0,
    file_context: str | None = None,
    file_context_project: str | None = None,
    namespace: str | None = None,
    include_invalidated: bool = False,
    tuning: RetrievalTuningConfig | None = None,
    include_warden_status: bool = False,
    trace: bool = False,
    update_access: bool = True,
    source_memory_limit: int | None = None,
    counted_verdict_limit: int | None = None,
    source_memory_sources: tuple[str, ...] | None = None,
    owned_tasks: list[asyncio.Task[Any]],
) -> RecallResult:
    # update_access=False makes recall a pure read: no last_accessed touches, no
    # edge-weight reinforcement, no rehydration scheduling. For measurement probes
    # (view-entropy) that must not reinforce the very nodes they measure.
    scalar_scope = legacy_scalar_read_scope(namespace)
    namespace = optional_recall_namespace(namespace)
    temporal = capture_recall_temporal(query)
    _t_total = perf_counter()
    _t_phases: dict[str, int] = {}
    tuning = tuning or RetrievalTuningConfig()
    limit_note = None
    if limit_is_explicit and limit > MAX_EXPLICIT_RECALL_RESULTS:
        limit_note = f"Requested {limit} results. Recall allows up to {MAX_EXPLICIT_RECALL_RESULTS}."
        limit = MAX_EXPLICIT_RECALL_RESULTS
    configured_guards = tuple(name for name, enabled in (
        ("scope", tuning.enable_warden_gate), ("oracle_admission", tuning.enable_warden_gate),
        ("contradiction", tuning.enable_contradiction_interrupt),
    ) if enabled)
    warden_status = WardenExecutionStatus(
        configured_guards=configured_guards, master_enabled=tuning.enable_warden_gate,
        state="not_run" if configured_guards else "disabled",
    )
    authority_layer: list[ScalarAuthorityVerdict] = []

    # --- Pending episode wait ---
    visible_pending_rows: list[dict[str, object]] = []
    pending_entity_uuids: list[str] = []
    if wait_for_pending:
        _t = perf_counter()
        try:
            visible_pending_rows, pending_entity_uuids = (
                await service._wait_for_pending_episodes(
                    query, limit, pending_wait_timeout_s, namespace=namespace,
                    include_session=include_session, session_id=session_id,
                )
            )
        except _PROGRAMMING_ERRORS:
            raise
        except Exception as exc:
            logger.error(
                "Pending-episode wait failed query=%s; continuing with normal recall: %s",
                query_ref(query),
                exc.__class__.__name__,
                exc_info=withheld_exc_info(exc),
            )
        _t_phases["pending_wait"] = int((perf_counter() - _t) * 1000)

    # --- Phase 1: candidate generation (hybrid, or keyword-only if cosine is unavailable) ---
    # Preserve the existing opaque attribution for healthy fused results.
    entity_search_source = CandidateSource.VECTOR
    entity_search_note: str | None = None
    _t = perf_counter()
    group_ids = recall_group_ids(namespace)
    source_map: dict[str, CandidateSource] = {}
    contributing_source_map: dict[str, frozenset[CandidateSource]] = {}
    score_kind_map: dict[str, RetrievalScoreKind] = {}
    rank_shadow: dict[str, dict[str, int]] = {}
    rank_shadow_warning: str | None = None
    invalid_vector_uuids: set[str] = set()
    search_error: str | None = None
    facet_active_trace: FacetShadowTrace | None = None
    facet_active_warning: str | None = None
    facet_active_pool: frozenset[str] = frozenset()
    normalized_query_files: tuple[str, ...] | None = None

    async def get_query_files() -> tuple[str, ...]:
        nonlocal normalized_query_files
        if normalized_query_files is None:
            normalized = (
                await service._normalize_file_context_path(file_context, file_context_project)
                if file_context else ""
            )
            normalized_query_files = (normalized,) if normalized else ()
        return normalized_query_files

    # Resolve and invoke the async adapter outside the recovery boundary. A missing
    # method or a bad call signature is a wiring error, not an outage. The provider
    # can throw different exceptions while awaiting (e.g. Graphiti decoding bad rows).
    search = service.graphiti_client.search_scored(
        query, num_results=candidate_k, group_ids=group_ids
    )
    try:
        search_results = await search
    except Exception as exc:
        search_error = f"graphiti_search_unavailable:{exc.__class__.__name__}"
        logger.error(
            "Graphiti search unavailable (degraded mode); query=%s preset=%s namespace=%r "
            "falling back to empty results: %s",
            query_ref(query),
            preset.value,
            namespace,
            exc.__class__.__name__,
            exc_info=withheld_exc_info(exc),
        )
        search_results = []
        source_map = {}
        contributing_source_map = {}
        score_kind_map = {}
    else:
        if isinstance(search_results, KeywordOnlyEntityHits):
            entity_search_source = CandidateSource.BM25
            entity_search_note = "Recall used keyword-only entity search; semantic matches may be missing."
        # Never let a corrupt search score become a valid-looking FACET rank. Keyword-only
        # status is read above, because the filtered list is a plain list.
        finite_search = []
        for uuid, name, score in search_results:
            try:
                numeric_score = float(score)
            except (ValueError, TypeError, OverflowError):
                continue  # bad score affects only this row
            if math.isfinite(numeric_score):
                finite_search.append((uuid, name, numeric_score))
        invalid_row_count = len(search_results) - len(finite_search)
        if invalid_row_count:
            logger.warning(
                "Dropped %d of %d entity search rows with a non-finite score; query=%s namespace=%r",
                invalid_row_count, len(search_results), query_ref(query), namespace,
            )
        finite_uuids = {uuid for uuid, _, _ in finite_search}
        invalid_vector_uuids = {uuid for uuid, _, _ in search_results} - finite_uuids
        search_results = finite_search
        source_map = {uuid: entity_search_source for uuid, _, _ in search_results}
        contributing_source_map = {
            uuid: frozenset({entity_search_source})
            for uuid, _, _ in search_results
        }
        score_kind_map = {
            uuid: RetrievalScoreKind.GRAPHITI_RRF for uuid, _, _ in search_results
        }
        if trace:
            try:
                ranked = await service.graphiti_client.search_ranked_by_method(
                    query,
                    methods=(
                        ["bm25"] if entity_search_source == CandidateSource.BM25
                        else ["bm25", "cosine_similarity"]
                    ),
                    num_results=candidate_k,
                    group_ids=group_ids,
                )
                for method, rows in ranked.items():
                    rank_key = "bm25_rank" if method == "bm25" else "cosine_rank"
                    for rank, (uuid, _name) in enumerate(rows, start=1):
                        rank_shadow.setdefault(uuid, {})[rank_key] = rank
            except Exception as exc:
                rank_shadow_warning = (
                    f"rank_method_shadow_unavailable:{exc.__class__.__name__}"
                )
                logger.error(
                    "Rank-method shadow unavailable: %s",
                    exc.__class__.__name__,
                    exc_info=withheld_exc_info(exc),
                )

    # Resolve scope before ranking. Inject linked candidates only after fusion.
    resolved_file_context_project = file_context_project
    file_linked_uuids: list[str] = []
    if file_context:
        file_started = perf_counter()
        try:
            # Keep legacy adapters and instance-level resolver overrides working.
            resolve = service._resolve_file_context
            resolve_with_project = getattr(service, "_resolve_file_context_with_project", None)
            if (
                resolve_with_project is not None
                and getattr(resolve, "__self__", None) is service
                and getattr(resolve, "__func__", None)
                is getattr(type(service), "_resolve_file_context", None)
            ):
                file_linked_uuids, inferred_project = await resolve_with_project(
                    file_context, file_context_project,
                    **({"namespace": namespace} if namespace is not None else {}),
                )
                if resolved_file_context_project is None and inferred_project:
                    resolved_file_context_project = inferred_project
            else:
                file_linked_uuids = await resolve(
                    file_context, file_context_project,
                    **({"namespace": namespace} if namespace is not None else {}),
                )
        except Exception:
            logger.exception(
                "File context resolution failed path=%r project=%r; continuing without linked candidates",
                file_context,
                file_context_project,
            )
        file_elapsed = perf_counter() - file_started
        _t_phases["file_context"] = int(file_elapsed * 1000)
        _t += file_elapsed  # Exclude file resolution from vector search timing.

    # Experimental active FACET lane. FACET can only rank candidates already
    # retrieved into the bounded pool; it never expands graph scope. Fuse its
    # convergence order with the existing best-first order so downstream scoring
    # and oracle ranking receive a real facet-influenced similarity signal.
    if tuning.enable_facet_candidates and search_results:
        facet_started = perf_counter()
        facet_pool = [uuid for uuid, _name, _score in search_results]
        facet_status = "error"
        try:
            facet_active_trace = await service._run_facet_pass(
                query,
                namespace,
                facet_pool,
                query_project=resolved_file_context_project,
                query_files=await get_query_files(),
                active=True,
            )
            facet_active_pool = frozenset(facet_pool)
            facet_name_map = {uuid: name for uuid, name, _score in search_results}
            facet_hits = [
                (row.candidate_id, facet_name_map[row.candidate_id])
                for row in facet_active_trace.rows
                if row.candidate_id in facet_name_map
            ]
            # The ordered rows in trace.facet_active already expose the lane's ranks.
            if isinstance(facet_active_trace, FacetReaderUnavailableTrace):
                facet_active_warning = facet_active_trace.note
                facet_status = "unavailable"
            elif facet_hits and tuning.facet_weight > 0.0:
                previous_sources = dict(source_map)
                previous_contributors = dict(contributing_source_map)
                base_scores = {uuid: score for uuid, _name, score in search_results}
                fused = weighted_rrf_multi(
                    [
                        FusionLane(
                            entity_search_source,
                            [(uuid, name) for uuid, name, _score in search_results],
                        ),
                        FusionLane(
                            CandidateSource.FACET,
                            facet_hits,
                            weight=tuning.facet_weight,
                        ),
                    ],
                    limit=candidate_k,
                )
                facet_matches = {
                    row.uuid for row in fused if CandidateSource.FACET in row.contributing_sources
                }
                # Non-matches retain the real base score and its floor behavior. Rebuilding
                # their score from rank alone could promote an unrelated low-similarity hit.
                search_results = [
                    (row.uuid, row.name, row.similarity if row.uuid in facet_matches else base_scores[row.uuid])
                    for row in fused
                ]
                # FACET changes ranking but does not grant a new floor exemption;
                # retain the original admission source and add FACET as provenance.
                source_map = {
                    row.uuid: previous_sources.get(row.uuid, row.source)
                    for row in fused
                }
                contributing_source_map = {
                    row.uuid: frozenset(
                        set(previous_contributors.get(row.uuid, frozenset()))
                        | set(row.contributing_sources)
                    )
                    for row in fused
                }
                score_kind_map.update({
                    uuid: RetrievalScoreKind.WEIGHTED_RRF_NORMALIZED for uuid in facet_matches
                })
                facet_active_warning = "facet: active_rank_fusion"
                facet_status = "fused"
            elif not facet_hits:
                facet_active_warning = "active facet found no overlaps; base ranking retained."
                facet_status = "no_overlap"
            else:
                facet_active_warning = "active facet weight is zero; base ranking retained."
                facet_status = "zero_weight"
        except _PROGRAMMING_ERRORS:
            facet_status = "programming_error"
            raise
        except Exception as exc:
            facet_active_warning = f"active facet unavailable:{exc.__class__.__name__}"
            logger.error(
                "Active FACET lane unavailable; retaining base ranking: %s",
                exc.__class__.__name__,
                exc_info=withheld_exc_info(exc),
            )
        finally:
            record_mcp_event(
                kind="background",
                operation="facet_active",
                payload={"pool": len(facet_pool)},
                result={"status": facet_status},
                duration_ms=int((perf_counter() - facet_started) * 1000),
                success=facet_status in {"fused", "no_overlap", "zero_weight"},
                namespace=namespace,
            )
    _t_phases["vector_search"] = int((perf_counter() - _t) * 1000)

    # menhir #171: start the source-memory lane now so its episode search overlaps the
    # metadata and adjacency phases instead of adding to them. Its query embedding is a cache
    # hit (Graphiti's vector search just embedded the same text). Awaited below where it was
    # awaited before, so results, notes and return paths are unchanged. The helper never raises
    # and is read-only. If recall raises before awaiting it, ``run_recall`` cancels it.
    source_memory_task = asyncio.create_task(_build_source_memories(
        service, query, namespace, tuning, source_memory_limit,
        include_session=include_session, sources=source_memory_sources,
    ))
    owned_tasks.append(source_memory_task)

    # Independent sources below must run even when semantic search is empty or failed.
    # Pending-only fallback is assembled after those sources have had a chance to contribute.
    if not search_results and pending_entity_uuids:
        search_results = [(uuid, uuid, PENDING_ENTITY_SIMILARITY) for uuid in pending_entity_uuids]

    candidate_uuids = list(dict.fromkeys(pending_entity_uuids + [uuid for uuid, _, _ in search_results]))
    similarity_map = {uuid: score for uuid, _, score in search_results}
    for uuid in pending_entity_uuids:
        similarity_map[uuid] = (
            0.0 if uuid in invalid_vector_uuids
            else max(similarity_map.get(uuid, 0.0), PENDING_ENTITY_SIMILARITY)
        )
        # Pending entities are injected by provenance; their PENDING source
        # overrides any search attribution and exempts them from the floor.
        source_map[uuid] = CandidateSource.PENDING
        contributing_source_map[uuid] = (
            contributing_source_map.get(uuid, frozenset()) | {CandidateSource.PENDING}
        )
        score_kind_map[uuid] = RetrievalScoreKind.SOURCE_PRIOR

    # --- File context: inject file-linked semantic candidates ---
    if file_linked_uuids:
        logger.debug(
            "File context resolved %d semantic UUIDs from path=%r project=%s",
            len(file_linked_uuids), file_context, resolved_file_context_project,
        )
        candidate_uuids = list(dict.fromkeys(candidate_uuids + file_linked_uuids))
        for uuid in file_linked_uuids:
            if uuid not in similarity_map:
                similarity_map[uuid] = (
                    0.0 if uuid in invalid_vector_uuids else FILE_LINKED_BASELINE_SIMILARITY
                )
                # Only attribute FILE_LINKED when this uuid is a pure
                # file-context injection (not already a search/pending
                # hit), matching the similarity-prior condition above.
                source_map[uuid] = CandidateSource.FILE_LINKED
                contributing_source_map[uuid] = frozenset({CandidateSource.FILE_LINKED})
                score_kind_map[uuid] = RetrievalScoreKind.SOURCE_PRIOR

    # --- Metadata fetch + filter (before adjacency, so hidden nodes don't affect ranking) ---
    _t = perf_counter()
    metadata_rows = (
        await asyncio.to_thread(service.graph_adapter.fetch_candidate_metadata, candidate_uuids)
        if candidate_uuids else []
    )
    metadata_by_uuid: dict[str, dict[str, object]] = {}
    for row in metadata_rows:
        uuid = str(row.get("uuid") or "").strip()
        if not uuid:
            logger.error(
                "Recall skipped malformed metadata row with no uuid; keys=%s",
                sorted(str(key) for key in row),
            )
            continue
        metadata_by_uuid[uuid] = row

    warden_status.missing_candidate_metadata = sum(u not in metadata_by_uuid for u in candidate_uuids)
    # Per-row clock reads turn identical timestamps into different recency scores (#1039).
    scoring_now = datetime.now(timezone.utc)
    candidate_inputs: list[dict[str, object]] = []
    for uuid in candidate_uuids:
        meta = metadata_by_uuid.get(uuid)
        if meta is None:
            continue
        if not _memory_admitted(
            service, meta, include_session=include_session, session_id=session_id,
            namespace=namespace,
        ):
            continue
        scope = str(meta.get("scope") or NodeScope.SESSION)
        freshness = str(meta.get("freshness") or FreshnessState.ACTIVE)
        is_superseded_view = bool(meta.get("is_view")) and meta.get("view_current") is not True
        try:
            edge_count = int(meta.get("edge_count") or 0)
            similarity = float(similarity_map.get(uuid, 0.0))
            if not math.isfinite(similarity):
                raise ValueError("candidate similarity is not finite")
            last_accessed_days_ago = days_ago(meta.get("last_accessed"), now=scoring_now)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.error(
                "Recall skipped malformed candidate metadata uuid=%r keys=%s: %s: %s",
                uuid,
                sorted(str(key) for key in meta),
                exc.__class__.__name__,
                exc,
                exc_info=True,
            )
            continue
        candidate_inputs.append(
            {
                "uuid": uuid,
                "name": str(meta.get("name") or uuid),
                "content": _select_candidate_content(meta, preset=preset),
                "scope": scope,
                "memory_type": str(meta.get("type") or "SEMANTIC"),
                "similarity": similarity,
                "last_accessed_days_ago": last_accessed_days_ago,
                "edge_count": edge_count,
                "freshness": freshness,
                "has_conflict": bool(meta.get("conflict_group_id")),
                "conflict_status": meta.get("conflict_status") or None,
                "source": source_map.get(uuid, CandidateSource.VECTOR),
                "contributing_sources": contributing_source_map.get(uuid, frozenset()),
                "retrieval_score_kind": score_kind_map.get(
                    uuid, RetrievalScoreKind.GRAPHITI_RRF
                ),
                "bm25_rank": rank_shadow.get(uuid, {}).get("bm25_rank"),
                "cosine_rank": rank_shadow.get(uuid, {}).get("cosine_rank"),
                "is_superseded_view": is_superseded_view,
                "view_kind": meta.get("view_kind"),
                "status": meta.get("status"),
                "artifact_status": meta.get("artifact_status"),
                "superseded_by": meta.get("superseded_by"),
                "needs_review": meta.get("needs_review") is True,
                "review_reason": meta.get("review_reason"),
                "review_flagged_at": meta.get("review_flagged_at"),
                "verifier_evidence": parse_verifier_evidence(meta.get("verifier_evidence")),
            }
        )
    _t_phases["metadata_fetch"] = int((perf_counter() - _t) * 1000)

    # Pre-initialize: populated by the observation lane if it runs; read by the scalar_history
    # advisory lane below regardless of whether authority injection is enabled.
    _obs_slots_for_history: set[tuple[str, str, str, str, str]] = set()
    # Best observation cosine per slot: the history lane's relevance score (#243).
    _obs_slot_best_cosine: dict[tuple[str, str, str, str, str], float] = {}
    # Counted authority only (unit R): counted Views and their occurrences stay out of the ranked
    # list. _occurrence_obs_ids are the injected occurrence observations, dropped below when their
    # slot gets a counted verdict.
    _counted_authority_only = bool(
        getattr(service, "counting_recall_authority_only", True)
        and getattr(service, "counting_enabled", False))
    _occurrence_obs_ids: set[str] = set()
    observation_lane_note: str | None = None
    history_lane_note: str | None = None

    # --- Observation candidates (Phase 4a.2, flag-gated): inject :TypedAssertion observations ---
    # The recall pipeline is otherwise :Entity-only (fetch_candidate_metadata matches (n:Entity)),
    # so a typed-scalar observation ("I own 20 rare coins") is never a candidate. Search the
    # observation lane whenever either scalar feature needs query-dependent slots. Only
    # scalar_view_authority_enabled adds observations to candidate_inputs and performs the current-
    # value authority work below; history-only mode uses the same hits as a neutral discovery seam.
    # Injected HERE (before the empty-candidate early-return below) so observations can surface even
    # when NO :Entity candidate matched -- the exact "the fact lives only on the assertion log" case.
    # Only MATERIALIZABLE observations surface (the lane query filters superseded/binding_pending).
    # Flag-OFF -> no search, byte-identical recall. Failures never break recall.
    # scalar_scope preserves the existing single-spelling reads and winner preference (#1183, #1360).
    if service.scalar_view_authority_enabled or service.scalar_history_enabled:
        _t = perf_counter()
        # Phase 4b instrumentation: the additive authority path emits its own recall_audit events
        # (the legacy suppression path's events cover only suppression). One `authority_annotation`
        # event per injected slot records whether it LEADS or stays ADVISORY and the basis
        # (tier vs user-FOUNDS) -- so a MEASURE run can compute the wrongful-authority rate (a
        # `leads` with no user foundation) and confirm the lane fired. No-op when the toggle is off.
        from menhir.infrastructure.audit_trail import RECALL as _authority_audit
        if service.scalar_view_authority_enabled:
            _authority_audit.begin()
        # #923: the lane commits in two atomic stages, observations then authority. A failure
        # part-way restores the snapshot taken before the failing stage, so the caller never gets a
        # partial authority set (dicts are copied: a View that won search is upgraded in place).
        _lane_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
        _obs_stage_done = False
        try:
            obs_vec = await service.graphiti_client.embed_query(query)
            obs_hits = await asyncio.to_thread(
                service.graph_adapter.search_assertion_embeddings,
                obs_vec, limit=10, namespaces=[scalar_scope],
            )
            # Counting off: occurrence rows never enter recall. An operation the table does not know
            # is neither a value nor a counted happening, so it never enters recall either.
            # Approximate rows never enter the ranked list or the fold; they feed only the freshness
            # gate and the newer-approximate listing (#519), so they are taken before the filter.
            _approx_hits = [h for h in obs_hits if approximates_value(h.get("operation"))]
            obs_hits = [
                h for h in obs_hits
                if is_value_claim(h.get("operation"))
                or (service.counting_enabled and is_counting_occurrence(h.get("operation")))
            ]
            existing_uuids = (
                {str(c["uuid"]) for c in candidate_inputs}
                if service.scalar_view_authority_enabled else set()
            )
            obs_added = 0
            _obs_recall_mode = tuning.scalar_observation_recall
            _obs_recall_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            obs_slots: set[tuple[str, str, str, str, str]] = set()
            _obs_times: list[ObservationTime] = []  # freshness gate input, every hit with a slot
            # G17 (4a.3): subject_uuid -> subject_display of each surfaced observation, used to
            # resolve the QUERY's subject INDEPENDENTLY of the injection's provenance row (a named
            # third party the query mentions is rescued by matching its display in the query text).
            obs_subject_displays: dict[str, str] = {}
            obs_dedup_skip: set[str] = (
                _observation_dedup_skip_ids(obs_hits) if tuning.enable_observation_dedup else set()
            )
            _occurrence_slots_injected: set[tuple[str, str, str, str, str]] = set()
            _count_match = bool(service.counting_enabled) and bool(
                getattr(service.graph_adapter, "counting_match_enabled", True))
            _approx_by_id: dict[str, NewerApproximateValue] = {}
            for hit in _approx_hits:
                _a_id = str(hit.get("assertion_id") or "").strip()
                _a_subj = str(hit.get("subject_uuid") or "")
                _a_attr = str(hit.get("attribute") or "")
                _a_kind = str(hit.get("value_kind") or "")
                if not (_a_id and _a_subj and _a_attr and _a_kind):
                    continue
                _obs_times.append(ObservationTime(
                    assertion_id=_a_id,
                    slot=(_a_subj, _a_attr, str(hit.get("scope") or ""), _a_kind,
                          str(hit.get("unit") or "")),
                    operation=str(hit.get("operation") or ""), valid_at=hit.get("valid_at")))
                _approx_by_id[_a_id] = NewerApproximateValue(
                    assertion_id=_a_id, value=hit.get("value"),
                    quote=str(hit.get("stated_span") or "").strip(), valid_at=hit.get("valid_at"))
            for hit in obs_hits:
                try:
                    aid = str(hit.get("assertion_id") or "").strip()
                    span = str(hit.get("stated_span") or "").strip()
                    cos = hit.get("cosine")
                    if not aid or not span or cos is None or not math.isfinite(float(cos)):
                        continue
                    _subj = str(hit.get("subject_uuid") or "")
                    _attr = str(hit.get("attribute") or "")
                    _scope = str(hit.get("scope") or "")
                    _shaped = _count_match and is_counting_occurrence(hit.get("operation"))
                    if _shaped:
                        _m = match_slot_row(hit)
                        _attr = str(_m.get("attribute") or "")
                        _scope = str(_m.get("scope") or "")
                    _value_kind = str(hit.get("value_kind") or "")
                    _unit = str(hit.get("unit") or "")
                    if _subj and _attr and _value_kind:
                        _slot = (_subj, _attr, _scope, _value_kind, _unit)
                        obs_slots.add(_slot)
                        _obs_slot_best_cosine[_slot] = max(
                            float(cos), _obs_slot_best_cosine.get(_slot, float("-inf")))
                        _obs_times.append(ObservationTime(
                            assertion_id=aid, slot=_slot, operation=str(hit.get("operation") or ""),
                            valid_at=hit.get("valid_at")))
                    # History-only mode deliberately collects the matched slot but does not inject
                    # the raw observation or run scalar-state authority/suppression work.
                    if not service.scalar_view_authority_enabled:
                        continue
                    # A hit can supply the subject label without injecting its raw quote.
                    subject_display = str(hit.get("subject_display") or "").strip()
                    if _subj and subject_display:
                        obs_subject_displays.setdefault(_subj, subject_display)
                    if aid in obs_dedup_skip:
                        continue
                    if aid in existing_uuids:
                        continue
                    # Observation recall mode (#168): the slot is already collected above for the
                    # authority and history lanes; only the raw quote is kept out of the ranked
                    # list, where it displaced memories. The subject display still feeds G17.
                    if _obs_recall_mode == "off" or (
                        _obs_recall_mode == "gated" and float(cos) < _obs_recall_min_sim
                    ):
                        continue
                    if (_counted_authority_only and is_counting_occurrence(hit.get("operation"))
                            and _subj and _attr and _value_kind):
                        # At most one occurrence per slot; hits arrive best cosine first.
                        _occ_slot = (_subj, _attr, _scope, _value_kind, _unit)
                        if _occ_slot in _occurrence_slots_injected:
                            continue
                        _occurrence_slots_injected.add(_occ_slot)
                        _occurrence_obs_ids.add(aid)
                    existing_uuids.add(aid)
                    candidate_inputs.append({
                        "uuid": aid, "name": span, "content": span,
                        "scope": str(NodeScope.PERSISTENT), "memory_type": "OBSERVATION",
                        "similarity": float(cos), "last_accessed_days_ago": 0.0, "edge_count": 0,
                        "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                        "conflict_status": None, "source": CandidateSource.OBSERVATION,
                        "contributing_sources": frozenset({CandidateSource.OBSERVATION}),
                        # Raw cosine in [0, 1], like scalar-history; not RRF (#572).
                        "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                        "bm25_rank": None, "cosine_rank": None,
                        "is_superseded_view": False, "view_kind": None,
                    })
                    # Seed metadata so any oracle/provenance reader (and Phase 4a.4's slot-keyed
                    # View-authority lookup) can resolve the observation's slot + subject.
                    metadata_by_uuid[aid] = {
                        "name": span, "content": span, "namespace": hit.get("namespace"),
                        "valid_at": hit.get("valid_at"),
                        "ss_attribute": _attr if _shaped else hit.get("attribute"),
                        "ss_scope": _scope if _shaped else hit.get("scope"),
                        "ss_value_kind": hit.get("value_kind"), "ss_unit": hit.get("unit"),
                        "subject_uuid": hit.get("subject_uuid"),
                    }
                    obs_added += 1
                except Exception as exc:
                    logger.error(
                        "Recall skipped malformed observation hit id=%r: %s: %s",
                        hit.get("assertion_id"), exc.__class__.__name__, exc, exc_info=True,
                    )
            logger.debug("observation injection query=%s added=%d (k=10)", query_ref(query), obs_added)
            _obs_slots_for_history = obs_slots  # share with scalar_history lane below
            _lane_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
            _obs_stage_done = True

            # Phase 4a.4: for each SURFACED slot, DETERMINISTICALLY inject the current scalar_state
            # View by slot-keyed lookup (NOT embedding rank), so the authoritative CURRENT value
            # surfaces even when its View did not win ranking -- the G5 stale-value fix (the "how
            # many coins now" query returns 37, not the stale 20 the observation embedding matched).
            # A slot with no current View (abstained/expired -> current unknown by design) injects
            # nothing. Floor-exempt SCALAR_AUTHORITY source so the cosine floor never drops it.
            #
            # Phase 4b FOUNDATION GATE (G10/7.G): an injected View is always visible (additive), but
            # it is marked the CURRENT AUTHORITY (leads the answer) ONLY when its effective tier
            # rests on a SOURCE FOUNDATION (not `agent`-only probabilistic extraction, which
            # memory-governance.md forbids from self-authorizing). The effective tier is read from
            # the FOLD SSOT (current_authority) at as_of=now (G16 -- not the stamped snapshot; G19 --
            # not folding future in), cached per subject. Absent a foundation the View is injected as
            # ADVISORY (is_scalar_authority=False): the current value is still surfaced, just never
            # falsely presented as verified authority.
            from menhir.domain.scalar_view_authority import FOUNDATION_TIERS, QueryIntent
            from menhir.domain.scalar_view_suppression import authority_query_intent
            _now = temporal.now
            _same_slot = SameSlotEvidence(
                observations=_obs_times, hits=[*_approx_hits, *obs_hits], before=_now,
                verify=lambda hits: service.graph_adapter.verify_scalar_observation_sources(
                    hits, namespace=scalar_scope),
            )
            _authority_by_subject: dict[str, dict[tuple[str, str, str, str], str]] = {}
            # G13: an EXPIRED slot has NO current View by design; for a current-state (or bare) query
            # the recall must surface the EXPIRY VERDICT (last-known + date + current-UNKNOWN) so the
            # old observations never read as current. Historical/as-of intents (PREVIOUS_VALUE/
            # COMPARISON) are slice-B territory and are NOT expiry-verdicted here.
            _intent = authority_query_intent(query)
            # G13 slice B: an explicit "as of <date>" (COMPARISON) query leads with the deterministic
            # AS-OF FOLD at that date (absolutes + deltas folded up to <t>), NOT the current View and
            # NOT a raw observation ordering. History cues without a date (PREVIOUS_VALUE) carry no
            # resolvable timestamp, so they fall through to ordinary ranking (slice A already keeps the
            # expiry verdict off a history query). Only an explicit date is folded here.
            # The scalar fold is world-time over currently materializable assertions.
            # It cannot reconstruct what was known before a later correction.
            _as_of_dt = temporal.cutoff if _intent == QueryIntent.COMPARISON and temporal.world_only else None
            _as_of_str = temporal.cutoff_text
            _asof_states_by_subject: dict[str, dict[tuple[str, str, str, str], Any]] = {}

            def _asof_state_for(subject_uuid: str, slot: tuple[str, str, str, str]):
                if subject_uuid not in _asof_states_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        res = svc.fold_entity(
                            subject_uuid, namespace=scalar_scope, as_of=_as_of_dt)
                        _asof_states_by_subject[subject_uuid] = {
                            (s.attribute, s.scope, s.value_kind, s.unit): s for s in res.states}
                    except Exception:
                        logger.exception("as-of fold failed subject=%r", subject_uuid)
                        _asof_states_by_subject[subject_uuid] = {}
                return _asof_states_by_subject[subject_uuid].get(slot)

            _expiries_by_subject: dict[str, dict[tuple[str, str, str, str], Any]] = {}

            def _expiry_for(subject_uuid: str, slot: tuple[str, str, str, str]):
                if subject_uuid not in _expiries_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        _expiries_by_subject[subject_uuid] = svc.current_expiries(
                            subject_uuid, namespace=scalar_scope, as_of=_now)
                    except Exception:
                        logger.exception(
                            "expiry read failed subject=%r; no verdict", subject_uuid)
                        _expiries_by_subject[subject_uuid] = {}
                return _expiries_by_subject[subject_uuid].get(slot)

            # G17 (4a.3): resolve the QUERY's subject INDEPENDENTLY of the injection provenance row,
            # so a View about subject B is never injected as authority for a query about subject A
            # (the cross-subject leak; Gate 2 was tautological because query/View/fact subjects all
            # came from one row). Two deterministic, I/O-free signals: (1) a first-person query
            # resolves the namespace's canonical self subject -- whose uuid is DETERMINISTIC,
            # uuid5("menhir-self:<ns>") (episode_lifecycle.ensure_self_entity), so no DB read; (2) a
            # named third party the query MENTIONS is rescued by matching a surfaced observation's
            # subject_display as a whole word in the query ("my dad's cars" -> the `dad` View is
            # allowed). When the query subject cannot be resolved (no first-person, no named match)
            # the set is empty and the gate is OPEN (today's behavior -- do not over-restrict).
            from menhir.services.replaced_value_match import resolve_query_subjects
            query_subjects = resolve_query_subjects(
                # The inferred self is a View gate only; event-history authority below stays
                # anchored-only.
                query, namespace, obs_subject_displays, inferred_self=_inferred_self_on(service))

            def _effective_tier(subject_uuid: str, slot: tuple[str, str, str, str]) -> str | None:
                if subject_uuid not in _authority_by_subject:
                    try:
                        svc = service.graph_adapter.scalar_state_service()
                        _authority_by_subject[subject_uuid] = svc.current_authority(
                            subject_uuid, namespace=scalar_scope, as_of=_now)
                    except Exception:
                        logger.exception(
                            "foundation-gate authority read failed subject=%r; advisory", subject_uuid)
                        _authority_by_subject[subject_uuid] = {}
                return _authority_by_subject[subject_uuid].get(slot)

            async def _assertion_contributor_payload(
                assertion_ids: list[str], relations: dict[str, str]
            ) -> dict[str, Any]:
                try:
                    return await asyncio.to_thread(
                        service.graph_adapter.fetch_assertion_contributors,
                        assertion_ids=assertion_ids, relations=relations, limit=8, namespace=scalar_scope)
                except Exception:
                    logger.exception("structured assertion provenance unavailable; returning head only")
                    return {"contributors": [], "total": None, "truncated": True, "next_offset": None}

            async def _view_contributor_payload(view_uuid: str) -> dict[str, Any]:
                try:
                    return await asyncio.to_thread(
                        service.graph_adapter.fetch_scalar_authority_contributors,
                        view_uuid=view_uuid, limit=8, offset=0,
                        namespace=scalar_scope)
                except Exception:
                    logger.exception("structured View provenance unavailable; returning head only")
                    return {"contributors": [], "total": 0, "next_offset": None}

            _stale_check = bool(getattr(service, "stale_lead_demotion", True))
            _newer_by_subject: dict[tuple[tuple[str, ...], str, datetime], RelatedEvidencePage | None] = {}

            async def _newer_related(
                subject_uuid: str, attribute: str, value_kind: str, after: datetime, *, before: datetime,
            ) -> list[str] | None:
                """[] means the lead stands; None means its freshness could not be verified."""
                if not _stale_check or value_kind not in DEMOTABLE_VALUE_KINDS:
                    return []
                subjects = (subject_uuid,)
                selves = (self_uuid_for_namespace(namespace), inferred_self_uuid_for_namespace(namespace))
                if _inferred_self_on(service) and subject_uuid in selves:
                    subjects = tuple(sorted(set(selves)))
                key = (subjects, value_kind, before)
                if key not in _newer_by_subject:
                    try:
                        rows = await asyncio.to_thread(
                            service.graph_adapter.newer_subject_assertions,
                            subject_uuids=list(subjects), value_kind=value_kind, before=before,
                            namespace=scalar_scope, limit=_STALE_LEAD_ATTR_LIMIT,
                            include_occurrences=bool(service.counting_enabled), count_match=_count_match,
                        )
                        _newer_by_subject[key] = RelatedEvidencePage.from_rows(
                            rows, before=before, limit=_STALE_LEAD_ATTR_LIMIT, value_kind=value_kind,
                        )
                    except Exception as exc:
                        # Class names and stack frames only: a graph error message can echo data.
                        logger.error(
                            "stale-lead read failed subject=%r (%s); advisory",
                            subject_uuid, type(exc).__name__, exc_info=withheld_exc_info(exc),
                        )
                        _newer_by_subject[key] = None
                page = _newer_by_subject[key]
                if page is None:
                    return None
                related = page.newer_attributes(attribute, after=after)
                if related is None:
                    logger.warning("stale-lead read hit its attribute limit slot=%r; advisory",
                                   (subject_uuid, attribute))
                return related

            auth_added = 0
            _counted_verdicts_emitted = 0
            _verdict_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            _authority_slots = obs_slots if service.scalar_view_authority_enabled else set()
            for (subj, attr, scp, vk, un) in _relevance_ordered_slots(
                    _authority_slots, _obs_slot_best_cosine):
                if not subj or not attr or not vk:
                    continue
                # G17 subject safety: skip the authority injection for a subject the query is NOT
                # about (when the query subject could be resolved). The observation candidate itself
                # already surfaced additively; only the View-as-authority is subject-gated.
                if query_subjects and subj not in query_subjects:
                    logger.debug(
                        "scalar-authority injection skipped cross-subject subj=%r (query subjects=%r)",
                        subj, query_subjects)
                    continue
                # Relevance gate (MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY, 0 = off): the
                # lane takes the 10 nearest assertions with no floor, so in a small namespace an
                # unrelated count (a gym visit for a clothing question) becomes a verdict. Scale is
                # Neo4j vector.similarity.cosine, (1+cos)/2: 0.5 means orthogonal.
                _best = _obs_slot_best_cosine.get((subj, attr, scp, vk, un), float("-inf"))
                if _verdict_min_sim > 0 and _best < _verdict_min_sim:
                    logger.debug(
                        "scalar-authority injection skipped low similarity slot=%r cosine=%.3f",
                        (subj, attr), _best)
                    continue
                if temporal.cutoff is not None and not temporal.world_only:
                    # There is no bitemporal scalar fold here; current Views are not historical answers.
                    continue
                if _intent == QueryIntent.COMPARISON and _as_of_dt is None:
                    # Without a world-time cutoff this scalar fold cannot answer the question.
                    # Do not substitute today's View for a historical knowledge lookup.
                    continue
                if _intent == QueryIntent.COMPARISON and _as_of_dt is not None:
                    # G13 slice B: lead with the AS-OF folded value at <date>; the current View is not
                    # the answer to "as of <date>". Founds-gated like the current authority.
                    st = await asyncio.to_thread(_asof_state_for, subj, (attr, scp, vk, un))
                    if st is not None:
                        auuid = _asof_candidate_uuid(
                            scalar_scope, _as_of_str, subj, attr, scp, vk, un)
                        if auuid not in existing_uuids:
                            existing_uuids.add(auuid)
                            a_founded = False
                            try:
                                a_founded = await asyncio.to_thread(
                                    service.graph_adapter.assertions_have_user_foundation,
                                    assertion_ids=list(st.contributor_ids),
                                    namespace=scalar_scope)
                            except Exception:
                                logger.exception(
                                    "as-of foundation read failed slot=%r; advisory", (subj, attr))
                            a_stale_by: list[str] | None = []
                            a_time = effective_evidence_time(st.valid_at, _as_of_dt)
                            if a_founded and a_time is not None and _as_of_dt <= _now:
                                # Use the fold's explicit world-time cutoff, never receipt time.
                                a_stale_by = await _newer_related(
                                    subj, attr, vk, a_time, before=_as_of_dt)
                            a_leads = (
                                a_founded and a_time is not None and a_stale_by == [] and _as_of_dt <= _now
                            )
                            aname = (f"{st.subject_display or 'user'}'s {attr} as of {_as_of_str} = "
                                     f"{st.value}.")
                            candidate_inputs.append({
                                "uuid": auuid, "name": aname, "content": aname,
                                "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                                "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                                "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                                "conflict_status": None,
                                "source": CandidateSource.SCALAR_AUTHORITY,
                                "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                                "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                                "bm25_rank": None, "cosine_rank": None,
                                "is_superseded_view": False,
                                "view_kind": "scalar_state",
                                "is_scalar_authority": a_leads,
                            })
                            metadata_by_uuid[auuid] = {
                                "name": aname, "content": aname,
                                "namespace": scalar_scope,
                                "view_kind": "scalar_state", "view_current": True,
                                "scalar_asof": _as_of_str, "as_of_value": st.value,
                                "valid_at": st.valid_at, "has_foundation": a_founded,
                            }
                            relations = {st.anchor_id: "CURRENT_ANCHOR"}
                            relations.update({i: "CONTRIBUTED_TO"
                                              for i in st.contributed_delta_ids})
                            relations.update({i: "SUPERSEDED_ANCHOR"
                                              for i in st.superseded_anchor_ids})
                            contributor_payload = await _assertion_contributor_payload(
                                [
                                    st.anchor_id, *st.contributed_delta_ids,
                                    *st.superseded_anchor_ids,
                                ],
                                relations,
                            )
                            authority_layer.append(ScalarAuthorityVerdict(
                                kind="as_of", status="leads" if a_leads else "advisory",
                                subject_uuid=subj, attribute=attr, scope=scp,
                                value_kind=vk, unit=un, value=st.value,
                                valid_at=st.valid_at, view_uuid=None,
                                has_foundation=a_founded,
                                contributors=_authority_contributors(contributor_payload),
                                contributors_total=contributor_payload.get("total"),
                                contributors_truncated=bool(contributor_payload.get("truncated")),
                            ))
                            _authority_audit.audit(
                                "authority_annotation", "leads" if a_leads else "advisory",
                                namespace=scalar_scope, subject_uuid=subj,
                                details={"kind": "as_of",
                                         "assertion_ids": sorted(st.contributor_ids),
                                         "user_foundation": a_founded,
                                         "related_stale_count": (
                                             None if a_stale_by is None else len(a_stale_by))})
                            auth_added += 1
                    continue
                view = await asyncio.to_thread(
                    service.graph_adapter.fetch_current_scalar_view_for_slot,
                    subject_uuid=subj, attribute=attr, scope=scp, value_kind=vk, unit=un,
                    namespace=scalar_scope,
                )
                if not view:
                    # G13: no current View. If the slot EXPIRED (value ended, no replacement) and the
                    # query is current-state / bare, inject the EXPIRY VERDICT so the old observations
                    # are never read as current. It LEADS only on a user foundation (the "used to own"
                    # was user-declared, via the expiry contributors' FOUNDS); else advisory.
                    if _intent in (QueryIntent.CURRENT_STATE, QueryIntent.AMBIGUOUS):
                        exp = await asyncio.to_thread(_expiry_for, subj, (attr, scp, vk, un))
                        if exp is not None:
                            euuid = _expiry_candidate_uuid(
                                scalar_scope, subj, attr, scp, vk, un)
                            if euuid not in existing_uuids:
                                existing_uuids.add(euuid)
                                e_founded = False
                                try:
                                    e_founded = await asyncio.to_thread(
                                        service.graph_adapter.assertions_have_user_foundation,
                                        assertion_ids=list(exp.contributor_ids),
                                        namespace=scalar_scope)
                                except Exception:
                                    logger.exception(
                                        "expiry foundation read failed slot=%r; advisory",
                                        (subj, attr))
                                expiry_stale_by: tuple[str, ...] | None = ()
                                e_time = effective_evidence_time(exp.valid_at, _now)
                                e_leads = bool(e_founded) and e_time is not None
                                if e_leads and tuning.scalar_view_freshness_gate:
                                    expiry_stale_by = await _same_slot.newer(
                                        (subj, attr, scp, vk, un), exp.valid_at)
                                # Same slot (freshness gate) and related slot (stale-lead check).
                                e_related_by: list[str] | None = []
                                if e_leads and expiry_stale_by == () and e_time is not None:
                                    e_related_by = await _newer_related(subj, attr, vk, e_time, before=_now)
                                e_leads = e_leads and expiry_stale_by == () and e_related_by == []
                                ename = (
                                    f"{exp.subject_display or 'user'}'s {attr}: EXPIRED. last known "
                                    f"{exp.expired_value} as of {exp.valid_at}; current {attr} UNKNOWN.")
                                candidate_inputs.append({
                                    "uuid": euuid, "name": ename, "content": ename,
                                    "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                                    "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                                    "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                                    "conflict_status": None,
                                    "source": CandidateSource.SCALAR_AUTHORITY,
                                    "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                                    "bm25_rank": None, "cosine_rank": None,
                                    "is_superseded_view": False,
                                    "view_kind": "scalar_state",
                                    "is_scalar_authority": e_leads,
                                })
                                metadata_by_uuid[euuid] = {
                                    "name": ename, "content": ename,
                                    "namespace": scalar_scope,
                                    "view_kind": "scalar_state", "view_current": True,
                                    "scalar_expiry": True, "expired_value": exp.expired_value,
                                    # No invalid_at/expired_at: this row's own claim ("current
                                    # value UNKNOWN") is current. The fold date ends the OLD value,
                                    # which the verdict text and authority layer carry.
                                    "valid_at": exp.valid_at,
                                    "has_foundation": e_founded,
                                }
                                contributor_payload = await _assertion_contributor_payload(
                                    list(exp.contributor_ids),
                                    {i: "EXPIRY_INPUT" for i in exp.contributor_ids},
                                )
                                authority_layer.append(ScalarAuthorityVerdict(
                                    kind="expired",
                                    status="leads" if e_leads else "advisory",
                                    subject_uuid=subj, attribute=attr, scope=scp,
                                    value_kind=vk, unit=un, value=exp.expired_value,
                                    valid_at=exp.valid_at, view_uuid=None,
                                    has_foundation=e_founded,
                                    contributors=_authority_contributors(contributor_payload),
                                    contributors_total=contributor_payload.get("total"),
                                    contributors_truncated=bool(contributor_payload.get("truncated")),
                                    newer_approximate=_listed_approximate(
                                        expiry_stale_by or (), _approx_by_id),
                                ))
                                _authority_audit.audit(
                                    "authority_annotation", "leads" if e_leads else "advisory",
                                    namespace=scalar_scope, subject_uuid=subj,
                                    details={"kind": "expiry",
                                             "assertion_ids": sorted(exp.contributor_ids),
                                             "user_foundation": e_founded,
                                             "stale_by": (list(expiry_stale_by)
                                                          if expiry_stale_by is not None else None),
                                             "related_stale_count": (
                                                 None if e_related_by is None
                                                 else len(e_related_by))})
                                auth_added += 1
                    continue
                if not _projection_is_recall_eligible(view):
                    continue
                if view.get("scalar_basis") == "counted" and not service.counting_enabled:
                    continue
                vuuid = str(view.get("uuid") or "").strip()
                if not vuuid:
                    continue
                # The client renders only N counted verdicts; a verdict past N would drop its
                # slot's occurrence evidence and show nothing, so skip it and keep the evidence.
                if (
                    _counted_authority_only
                    and view.get("scalar_basis") == "counted"
                    and counted_verdict_limit is not None
                    and _counted_verdicts_emitted >= counted_verdict_limit
                ):
                    candidate_inputs[:] = [
                        c for c in candidate_inputs if str(c.get("uuid") or "") != vuuid]
                    logger.debug(
                        "counted verdict past client limit=%d; slot kept as evidence view=%r",
                        counted_verdict_limit, vuuid)
                    continue
                view_already_ranked = vuuid in existing_uuids
                if not view_already_ranked:
                    existing_uuids.add(vuuid)
                vname = str(view.get("name") or f"{attr}: {view.get('value')}")
                tier = await asyncio.to_thread(_effective_tier, subj, (attr, scp, vk, un))
                # G14 slice 3 (10.G basis gate): the View leads on a SOURCE FOUNDATION, from EITHER
                # a trusted non-perception write path (effective tier not `agent`) OR -- the bridge
                # payoff -- the head's CURRENT_ANCHOR tracing to a declarant='user' :TurnEvidence
                # admission (FOUNDS edge). So an `agent`-tier extraction of an ADMITTED user statement
                # now leads in a Turn-capturing box, while `agent` extraction with no user admission
                # (Episodic fixtures) stays advisory. Additive: never weakens the 4b tier basis.
                tier_foundation = bool(tier) and tier in FOUNDATION_TIERS
                user_foundation = False
                if not tier_foundation:
                    try:
                        user_foundation = await asyncio.to_thread(
                            service.graph_adapter.scalar_view_has_user_foundation,
                            view_uuid=vuuid, namespace=scalar_scope)
                    except Exception:
                        logger.exception(
                            "foundation-gate FOUNDS read failed view=%r; advisory", vuuid)
                has_foundation = tier_foundation or user_foundation
                view_counted = view.get("scalar_basis") == "counted"
                # Wording flag: a counted View is a lower bound and never leads (F10).
                count_wording = view_counted and bool(
                    getattr(service, "counting_wording_enabled", True))
                # A history question ("did I have before") is not answered by the current value, so
                # the current View is shown but never leads it (#170).
                view_time = effective_evidence_time(view.get("valid_at"), _now)
                view_leads = (
                    has_foundation and view_time is not None and not view_counted
                    and _intent != QueryIntent.PREVIOUS_VALUE
                )
                # Freshness gate: a newer same-slot occurrence (unfolded) keeps the View advisory.
                # Not for counted Views: those are built from occurrences.
                view_stale_by: tuple[str, ...] | None = ()
                if view_leads and not view_counted and tuning.scalar_view_freshness_gate:
                    view_stale_by = await _same_slot.newer(
                        (subj, attr, scp, vk, un), view.get("valid_at"))
                    view_leads = view_stale_by == ()
                # Stale-lead check: a newer count in a related slot keeps the View advisory too.
                view_related_by: list[str] | None = []
                if view_leads and view_time is not None:
                    view_related_by = await _newer_related(subj, attr, vk, view_time, before=_now)
                    view_leads = view_related_by == []
                authority_candidate = {
                    "uuid": vuuid, "name": vname, "content": vname,
                    "scope": str(NodeScope.PERSISTENT), "memory_type": "SCALAR_STATE",
                    "similarity": 1.0, "last_accessed_days_ago": 0.0, "edge_count": 0,
                    "freshness": str(FreshnessState.ACTIVE), "has_conflict": False,
                    "conflict_status": None, "source": CandidateSource.SCALAR_AUTHORITY,
                    "contributing_sources": frozenset({CandidateSource.SCALAR_AUTHORITY}),
                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                    "bm25_rank": None, "cosine_rank": None,
                    "is_superseded_view": False,
                    "view_kind": "scalar_state",
                    # Phase 4b: lead ONLY on a foundation; else injected but advisory.
                    "is_scalar_authority": view_leads,
                }
                if view_counted and _counted_authority_only:
                    # Unit R: the counted View is stated by its verdict only, never ranked.
                    if view_already_ranked:
                        candidate_inputs[:] = [
                            c for c in candidate_inputs if str(c.get("uuid") or "") != vuuid]
                elif view_already_ranked:
                    # A View can win ordinary vector search before the deterministic slot lookup.
                    # Do not let UUID dedup skip its authority annotation (the wake_time e2e case):
                    # upgrade that same candidate in place and still emit the structured verdict.
                    for existing in candidate_inputs:
                        if str(existing.get("uuid") or "") == vuuid:
                            existing.update(authority_candidate)
                            break
                else:
                    candidate_inputs.append(authority_candidate)
                metadata_by_uuid[vuuid] = {
                    **metadata_by_uuid.get(vuuid, {}),
                    "name": vname, "content": vname, "namespace": view.get("namespace"),
                    "view_kind": "scalar_state", "view_current": True,
                    "ss_value": view.get("value"), "valid_at": view.get("valid_at"),
                    "effective_tier": tier, "has_foundation": has_foundation,
                    "tier_foundation": tier_foundation, "user_foundation": user_foundation,
                }
                contributor_payload = await _view_contributor_payload(vuuid)
                _verdict_contributors = _authority_contributors(contributor_payload)
                _verdict_total = int(contributor_payload.get("total", 0))
                _verdict_truncated = (contributor_payload.get("next_offset") is not None)
                _verdict_next_offset = contributor_payload.get("next_offset")
                authority_layer.append(ScalarAuthorityVerdict(
                    kind="current", status="leads" if view_leads else "advisory",
                    subject_uuid=subj, attribute=attr, scope=scp, value_kind=vk, unit=un,
                    value=view.get("value"), valid_at=view.get("valid_at"), view_uuid=vuuid,
                    has_foundation=has_foundation,
                    contributors=_verdict_contributors,
                    contributors_total=_verdict_total,
                    contributors_truncated=_verdict_truncated,
                    next_offset=_verdict_next_offset,
                    basis=view.get("scalar_basis") or None,
                    lower_bound=count_wording,
                    count_uncertain=view.get("count_uncertain"),
                    count_actions=view.get("count_actions"),
                    count_items=view.get("count_items"),
                    newer_approximate=_listed_approximate(view_stale_by or (), _approx_by_id),
                ))
                if _counted_authority_only and view.get("scalar_basis") == "counted":
                    _counted_verdicts_emitted += 1
                _authority_audit.audit(
                    "authority_annotation", "leads" if view_leads else "advisory",
                    namespace=scalar_scope, subject_uuid=subj,
                    details={"kind": "current", "view_uuid": vuuid,
                             "effective_tier": tier, "tier_foundation": tier_foundation,
                             "user_foundation": user_foundation,
                             "stale_by": (list(view_stale_by)
                                          if view_stale_by is not None else None),
                             "related_stale_count": (
                                 None if view_related_by is None else len(view_related_by))})
                auth_added += 1
            logger.debug("scalar-authority injection query=%s added=%d", query_ref(query), auth_added)
            # Lane summary: how many observations surfaced and how many authority annotations fired,
            # under which intent -- the top-line the MEASURE run reads to confirm the lane ran.
            if service.scalar_view_authority_enabled:
                _authority_audit.audit(
                    "observation_lane", "surfaced", namespace=scalar_scope,
                    details={"observations_added": obs_added,
                             "authority_annotations": auth_added,
                             "intent": _intent.value, "query_ref": query_ref(query)})
        except Exception as exc:
            _lane_snapshot.restore(candidate_inputs, metadata_by_uuid, authority_layer)
            if not _obs_stage_done:
                _obs_slots_for_history = set()
                _obs_slot_best_cosine.clear()
                _occurrence_obs_ids.clear()
            if _circuit_open_cause(exc) is not None:
                # #642: expected while the embed breaker refuses; recall already carries its note.
                logger.info(
                    "observation injection skipped: embedding unavailable (%s)",
                    _circuit_open_cause(exc))
            else:
                logger.error(
                    "observation injection failed query=%s; leaving recall unchanged: %s",
                    query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
                )
                observation_lane_note = (
                    "Scalar authority lane failed; current-value verdicts were omitted."
                    if _obs_stage_done else
                    "Scalar observation lane failed; observation and authority results were omitted.")
                if service.scalar_view_authority_enabled:
                    _authority_audit.audit(
                        "observation_lane", "rolled_back", namespace=scalar_scope,
                        details={"error_type": exc.__class__.__name__, "query_ref": query_ref(query),
                                 "stage": "authority" if _obs_stage_done else "observation"})
        _t_phases["observation_lane"] = int((perf_counter() - _t) * 1000)

    # --- Scalar history advisory lane (flag-gated) ---
    # When scalar_history_enabled, surface scalar_history Views as advisory context for
    # slots discovered by the observation lane above. This is the Slice 3 recall contract:
    # - activate for history/change/comparison questions;
    # - activate as bounded support when a current-state query has no anchored scalar state;
    # - remain below an authoritative scalar_state head when both exist;
    # - label delta-only slots "advisory history — not an absolute current total";
    # - include contributor IDs for provenance inspection.
    # Must NOT: pass the current-anchor foundation check, enter the scalar authority layer,
    # suppress raw memories, convert latest delta to absolute, add delta entries,
    # use recorded/ingest time as the displayed event time.
    # Failures never break recall. Flag-OFF -> the generic exclusion above already prevents
    # scalar_history Views from leaking through vector/entity retrieval.
    #
    if service.scalar_history_enabled and _obs_slots_for_history:
        _t = perf_counter()
        # #923: atomic like the observation lane; a failure on any slot drops every addition.
        _history_snapshot = _LaneSnapshot.take(candidate_inputs, metadata_by_uuid, authority_layer)
        try:
            from menhir.domain.scalar_view_authority import QueryIntent
            from menhir.domain.scalar_view_suppression import authority_query_intent
            _sh_intent = authority_query_intent(query)
            _sh_wants_history = (
                _query_wants_history(query, enabled=tuning.enable_intent_lens)
                or _sh_intent in (QueryIntent.COMPARISON, QueryIntent.PREVIOUS_VALUE)
            )
            _sh_existing = {str(c["uuid"]) for c in candidate_inputs}
            _sh_added = 0
            _sh_min_sim = float(tuning.scalar_verdict_min_similarity or 0.0)
            for (subj, attr, scp, vk, un) in _relevance_ordered_slots(
                    _obs_slots_for_history, _obs_slot_best_cosine):
                if not subj or not attr or not vk:
                    continue
                # Same relevance gate as the authority loop: a history verdict is a verdict too.
                if _sh_min_sim > 0 and _obs_slot_best_cosine.get(
                        (subj, attr, scp, vk, un), float("-inf")) < _sh_min_sim:
                    continue
                # Read gate: history/comparison → unless the slot's View is counted; current-state
                # → only when no scalar_state View exists (bounded support for unanchored slots).
                _state_view = await asyncio.to_thread(
                    service.graph_adapter.fetch_current_scalar_view_for_slot,
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    namespace=scalar_scope,
                )
                if (
                    _state_view
                    and _projection_is_recall_eligible(_state_view)
                    and not (
                        _state_view.get("scalar_basis") == "counted"
                        and not service.counting_enabled
                    )
                    # A counted slot is stated by its counted verdict; its history would repeat it.
                    and (not _sh_wants_history or _state_view.get("scalar_basis") == "counted")
                ):
                    continue  # scalar_state leads; history stays off
                hv = await asyncio.to_thread(
                    service.graph_adapter.fetch_scalar_history,
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    namespace=scalar_scope,
                )
                if not hv or not _projection_is_recall_eligible(hv):
                    continue
                if not service.counting_enabled and _scalar_history_has_occurrences(hv):
                    continue  # built with counting on; stale until the flag sweep rebuilds it
                if not _scalar_history_records_change(hv):
                    continue  # one restated value is not history (#243)
                huuid = str(hv.get("uuid") or "").strip()
                if not huuid or huuid in _sh_existing:
                    continue
                _sh_existing.add(huuid)
                hcontent = _render_scalar_history_content(hv)
                hname = (
                    f"advisory history: {attr} ({scp})"
                    if scp else f"advisory history: {attr}"
                )
                candidate_inputs.append({
                    "uuid": huuid, "name": hname, "content": hcontent,
                    "scope": str(NodeScope.PERSISTENT),
                    "memory_type": "SCALAR_HISTORY",
                    # The slot's best observation cosine, so an off-topic slot ranks (or floors)
                    # as weakly as its match; a fixed prior outranked relevant facts (#243).
                    "similarity": _obs_slot_best_cosine.get(
                        (subj, attr, scp, vk, un), 0.0),
                    "last_accessed_days_ago": _scalar_history_evidence_days_ago(hv),
                    "edge_count": 0,
                    "freshness": str(FreshnessState.ACTIVE),
                    "has_conflict": False, "conflict_status": None,
                    "source": CandidateSource.OBSERVATION,
                    "contributing_sources": frozenset({CandidateSource.OBSERVATION}),
                    "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR,
                    "bm25_rank": None, "cosine_rank": None,
                    "is_superseded_view": False,
                    "view_kind": "scalar_history",
                    "is_scalar_authority": False,  # NEVER authority
                })
                metadata_by_uuid[huuid] = {
                    "name": hname, "content": hcontent,
                    "namespace": scalar_scope,
                    "view_kind": "scalar_history", "view_current": True,
                    "entry_count": int(hv.get("entry_count") or 0),
                    "payload_entry_count": int(
                        hv.get("payload_entry_count")
                        if hv.get("payload_entry_count") is not None
                        else len(hv.get("entries") or [])
                    ),
                    "omitted_entry_count": int(hv.get("omitted_entry_count") or 0),
                }
                authority_layer.append(ScalarAuthorityVerdict(
                    kind="history", status="advisory",
                    subject_uuid=subj, attribute=attr, scope=scp,
                    value_kind=vk, unit=un,
                    value=None, valid_at=hv.get("last_valid_at"),
                    view_uuid=huuid, has_foundation=False,
                    contributors=tuple(
                        ScalarAuthorityContributor(
                            assertion_id=str(e.get("assertion_id") or ""),
                            relation="HISTORY_ENTRY",
                            operation=str(e.get("operation") or ""),
                            value=e.get("value"),
                            stated_span=str(e.get("stated_span") or ""),
                            valid_at=str(e.get("valid_at") or ""),
                            evidence_tier=str(e.get("evidence_tier") or ""),
                            episode_uuid=str(e.get("episode_uuid") or ""),
                        )
                        for e in (hv.get("entries") or [])
                    ),
                    contributors_total=int(hv.get("entry_count") or 0),
                    contributors_truncated=bool(int(hv.get("omitted_entry_count") or 0) > 0),
                    next_offset=(
                        int(hv.get("payload_entry_count") or len(hv.get("entries") or []))
                        if int(hv.get("omitted_entry_count") or 0) > 0 else None
                    ),
                ))
                _sh_added += 1
            logger.debug(
                "scalar-history advisory lane query=%s added=%d", query_ref(query), _sh_added)
        except Exception as exc:
            _history_snapshot.restore(candidate_inputs, metadata_by_uuid, authority_layer)
            logger.error(
                "scalar-history advisory lane failed query=%s; leaving recall unchanged: %s",
                query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
            )
            if _circuit_open_cause(exc) is None:  # #642: the breaker note already says it
                history_lane_note = "Scalar history lane failed; history verdicts were omitted."
        _t_phases["scalar_history_lane"] = int((perf_counter() - _t) * 1000)

    # --- Counted authority only (unit R, flag-gated): a counted slot's occurrences leave recall ---
    if _counted_authority_only and authority_layer:
        try:
            candidate_inputs = _drop_counted_occurrence_observations(
                candidate_inputs, metadata_by_uuid, authority_layer, _occurrence_obs_ids)
        except Exception as exc:
            logger.error(
                "counted-occurrence drop failed query=%s; leaving recall unchanged: %s",
                query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
            )

    # --- Step 7: current-state View authority suppression (follows the scalar lane) ---
    # Off by owner decision (HIDE_REPLACED_MEMORIES, #1672). When on, a current
    # scalar_state View may suppress an older PROVENANCE-LINKED graph fact for an explicit
    # current-state query, only if all six authority gates pass. Failures never break recall
    # (logged, recall proceeds unchanged).
    if scalar_view_suppression.HIDE_REPLACED_MEMORIES and service.scalar_view_authority_enabled and candidate_inputs:
        _t = perf_counter()
        try:
            # No namespace suppresses against the default silo, where its verdicts came from (#1183).
            suppressed = await service._plan_view_authority_suppression(
                query, scalar_scope, candidate_inputs)
            if suppressed:
                candidate_inputs = [
                    c for c in candidate_inputs if str(c["uuid"]) not in suppressed
                ]
        except Exception as exc:
            logger.error(
                "View-authority suppression failed query=%s; leaving recall unchanged: %s",
                query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
            )
        _t_phases["view_authority"] = int((perf_counter() - _t) * 1000)

    # --- Adjacency ---
    _t = perf_counter()
    eligible_uuids = [str(c["uuid"]) for c in candidate_inputs]
    adjacency_notes: list[str] = []
    adjacency_map, edge_index = (
        await service._compute_adjacency(
            eligible_uuids, namespace=namespace,
            degradation_notes=adjacency_notes, temporal=temporal,
        )
        if eligible_uuids else ({}, {})
    )
    _t_phases["adjacency"] = int((perf_counter() - _t) * 1000)

    candidates: list[CandidateData] = []
    for c in candidate_inputs:
        try:
            candidates.append(CandidateData(
                uuid=str(c["uuid"]),
                name=str(c["name"]),
                content=c["content"],
                scope=str(c["scope"]),
                memory_type=str(c["memory_type"]),
                similarity=float(c["similarity"]),
                last_accessed_days_ago=float(c["last_accessed_days_ago"]),
                edge_count=int(c["edge_count"]),
                adjacency_score=adjacency_map.get(str(c["uuid"]), 0.0),
                freshness=str(c["freshness"]),
                has_conflict=bool(c.get("has_conflict")),
                conflict_status=c.get("conflict_status") or None,
                source=c.get("source") or CandidateSource.VECTOR,  # type: ignore[arg-type]
                is_superseded_view=bool(c.get("is_superseded_view")),
                view_kind=c.get("view_kind") or None,
                status=c.get("status"),
                artifact_status=c.get("artifact_status"),
                superseded_by=c.get("superseded_by"),
                needs_review=c.get("needs_review") is True,
                review_reason=c.get("review_reason"),
                review_flagged_at=c.get("review_flagged_at"),
                verifier_evidence=c.get("verifier_evidence") or (),
                retrieval_score=float(c["similarity"]),
                retrieval_score_kind=c.get("retrieval_score_kind")
                or RetrievalScoreKind.GRAPHITI_RRF,  # type: ignore[arg-type]
                bm25_rank=c.get("bm25_rank"),  # type: ignore[arg-type]
                cosine_rank=c.get("cosine_rank"),  # type: ignore[arg-type]
                contributing_sources=c.get("contributing_sources") or frozenset(),  # type: ignore[arg-type]
                is_scalar_authority=bool(c.get("is_scalar_authority")),
            ))
        except Exception as exc:
            logger.error(
                "Recall skipped invalid candidate uuid=%r: %s: %s",
                c.get("uuid"),
                exc.__class__.__name__,
                exc,
                exc_info=True,
            )

    # --- Source-memory lane (additive; enabled by deployment default) ---
    # AMA-Bench supersession A/B: the namespace's most similar episode memories (across sessions) by embedding
    # similarity, each with its time, NEXT TO the ranked results (never fused) fixed 41
    # answers and broke 19 (sign test p=0.006); "latest X" stale answers fell 9 -> 3.
    # Runs on EVERY return path (including the no-candidate fallbacks) so the section
    # is available even when semantic search found nothing. `results` and
    # `candidates_evaluated` are identical with the lane on or off; a lane failure
    # degrades to a note append, never to a failed recall.
    source_memories, source_memory_note, source_memory_ms = await source_memory_task
    if source_memory_ms:
        _t_phases["source_memories"] = source_memory_ms
    # Read after every lane ran so refusals during this recall are reflected.
    breaker_note = embed_breaker_note(service.graphiti_client)
    shared_note = " | ".join(n for n in (
        limit_note, breaker_note or entity_search_note, source_memory_note, observation_lane_note, history_lane_note,
        facet_active_warning, *adjacency_notes,
    ) if n) or None

    # Later values come from the scalar lane; with it off, only the graph's own marks are used (#1672).
    change_reader = getattr(service.graph_adapter, "backend", None) if service.scalar_view_authority_enabled else None
    if not candidates:
        if tuning.enable_change_labels and source_memories:
            _, source_memories, change_note = await label_recall(
                change_reader, query, [], source_memories, [], namespace=scalar_scope,
                temporal=temporal, slot_similarity=_obs_slot_best_cosine, phases=_t_phases,
            )
            shared_note = " | ".join(n for n in (shared_note, change_note) if n) or None
        empty_trace = _empty_candidate_trace(
            enabled=trace, query=query, preset=preset, started_at=_t_total, phases=_t_phases,
            facet_active=facet_active_trace, rank_shadow_warning=rank_shadow_warning,
        )
        if visible_pending_rows:
            pending_note = (
                "Recall search backend failed; pending results may be incomplete."
                if search_error
                else None
            )
            if shared_note:
                pending_note = (
                    f"{pending_note} | {shared_note}"
                    if pending_note
                    else shared_note
                )
            pending_results = service._pending_fallback_results(
                visible_pending_rows, preset, limit, include_session=include_session, session_id=session_id,
            )
            warden_status.unchecked_pending = len(pending_results)
            return RecallResult(
                warden_status=warden_status if include_warden_status else None,
                warden_notice=warden_status.notice(),
                query=query,
                preset=preset.value,
                results=pending_results,
                candidates_evaluated=0,
                nodes_touched=0,
                note=pending_note,
                search_error=search_error,
                trace=empty_trace,
                authority_layer=tuple(authority_layer) or None,
                source_memories=source_memories,
                query_hint=_count_unavailable_note(service, query, namespace, authority_layer),
            )
        empty_note = (
            "Recall search backend failed; this is not a confirmed zero-match result."
            if search_error
            else None
        )
        if shared_note:
            empty_note = (
                f"{empty_note} | {shared_note}"
                if empty_note
                else shared_note
            )
        return RecallResult(
            warden_status=warden_status if include_warden_status else None,
            warden_notice=warden_status.notice(),
            query=query,
            preset=preset.value,
            results=[],
            candidates_evaluated=0,
            nodes_touched=0,
            note=empty_note,
            search_error=search_error,
            trace=empty_trace,
            authority_layer=tuple(authority_layer) or None,
            source_memories=source_memories,
            query_hint=_count_unavailable_note(service, query, namespace, authority_layer),
        )

    # --- Frontier provenance: derive evidence_kinds + project for the oracle/warden path ---
    # Only when a frontier portion will read it (active gate/ranking, oracle_combined, or shadow),
    # so the old path issues no extra query. Merged into metadata_by_uuid so both
    # _apply_frontier and the shadow see it.
    if tuning.enable_cross_encoder_rerank and not getattr(service, "rerank_model_dir", ""):
        try:  # a boot-time model download that failed is retried here, after a backoff
            retry_model_fetch_if_due(service)
        except Exception:  # noqa: BLE001 - never let the retry break recall
            logger.debug("rerank model fetch retry failed", exc_info=True)
    will_rerank = (
        tuning.ranking_strategy != RANKER_ORACLE_ONLY
        and tuning.enable_cross_encoder_rerank
        and bool(candidates)
        and bool(getattr(service, "rerank_model_dir", ""))
    )
    frontier_active = (
        tuning.enable_oracle_ranking
        or tuning.enable_warden_gate
        or (tuning.ranking_strategy == RANKER_ORACLE_COMBINED and will_rerank)
        or (trace and tuning.enable_assertion_shadow)
    )
    # Oracle ranking is not a Warden: with no guard configured, running the frontier must not
    # change the Warden receipt (state, counts, gaps). Only configured guards get a receipt.
    guard_status = warden_status if warden_status.configured_guards else None
    if frontier_active and candidate_inputs:
        _t = perf_counter()
        # Scalar/observation rows added by other lanes are not Entity graph hits.
        graph_candidate_ids = set(candidate_uuids)
        provenance_ids = [uuid for uuid in eligible_uuids if uuid in graph_candidate_ids]
        await service._attach_frontier_metadata(
            provenance_ids, metadata_by_uuid, warden_status=guard_status, namespace=namespace,
            include_current_edge_projection=temporal.world_only or temporal.cutoff is None or temporal.cutoff >= temporal.now,
        )
        _t_phases["frontier_metadata"] = int((perf_counter() - _t) * 1000)
        # Propagate :WorkArtifact-projected lifecycle fields (#579) onto CandidateData so
        # ScoredMemory -> memory_lifecycle_note sees them in recall_memories / context / REST.
        candidates = [
            replace(
                c,
                artifact_status=c.artifact_status or (metadata_by_uuid.get(c.uuid) or {}).get("artifact_status"),
                superseded_by=c.superseded_by or (metadata_by_uuid.get(c.uuid) or {}).get("superseded_by"),
            )
            for c in candidates
        ]

    temporal_roles = {
        c.uuid: temporal_role(temporal_fact_metadata(metadata_by_uuid.get(c.uuid) or {}), context=temporal)
        for c in candidates
    }
    # This eligibility fence is independent of optional ranking or Warden diagnostics.
    excluded_roles = {TemporalRole.NOT_YET_VALID, TemporalRole.NOT_YET_KNOWN, TemporalRole.INVALID_BOUNDS}
    if temporal.world_only and temporal.cutoff is not None:
        excluded_roles.add(TemporalRole.EXPIRED_WORLD)
    candidates = [c for c in candidates if temporal_roles[c.uuid] not in excluded_roles]
    will_rerank = will_rerank and bool(candidates)

    query_files = await get_query_files()

    # --- Cross-encoder rerank oracle (default on): replaces the RRF floor when it runs ---
    # Called once here: whether it succeeded decides the floor bypass and the result cap below,
    # and oracle_combined hands the same results to the combiner (no second inference).
    rerank: dict[str, float] | None = None
    rerank_results: dict[str, OracleResult] | None = None
    rerank_note: str | None = None
    # No model dir configured: the rerank is inert (default on, opt-in by configuring a model).
    if will_rerank:
        _t = perf_counter()
        rerank_oracle = CrossEncoderRerankOracle(
            model_dir=getattr(service, "rerank_model_dir", ""),
            device=getattr(service, "rerank_device", "auto"),
            top_n=tuning.rerank_top_n,
            timeout_s=getattr(service, "rerank_timeout_s", None),
        )
        rerank_results, rerank_note = await rerank_oracle.score_batch(
            QueryContext(text=query),
            [
                rerank_candidate(
                    c.uuid, getattr(c, "name", None),
                    (metadata_by_uuid.get(c.uuid) or {}).get("summary"), getattr(c, "content", None),
                )
                for c in _lane_injected_first(candidates, tuning.rerank_top_n)
            ],
        )
        if rerank_results is not None:
            rerank = logits_of(rerank_results)
            if rerank is None:
                # No candidate had an eligible logit: treat rerank as unavailable, preserving
                # the usual floor, oracle blend and result limit.
                rerank_results = None
                rerank_note = rerank_note or "rerank unavailable (no finite logits eligible); RRF floor applied"
                warn_once(f"recall rerank found no candidate with an eligible finite logit; floor applied "
                          f"(rerank_top_n={tuning.rerank_top_n})")
        _t_phases["rerank"] = int((perf_counter() - _t) * 1000)
    # The strategy that actually ordered this recall: without rerank logits every strategy
    # runs as oracle_only (floor + residual blend), as it did before strategies existed.
    effective_strategy = tuning.ranking_strategy if rerank is not None else RANKER_ORACLE_ONLY

    # --- Phase 2: score + rank ---
    _t = perf_counter()
    scoring_trace = ScoringTrace() if trace else None
    # Only candidates with real rerank logits bypass the floor. Score and trace
    # the same survivors so a rejected tail has neither a score nor a rank (#1285).
    scored = service.scoring_service.score_candidates(
        candidates, preset, min_similarity=MIN_SIMILARITY_THRESHOLD, trace=scoring_trace,
        reranked_uuids=frozenset(rerank) if rerank is not None else None,
    )
    if rerank is not None:
        scored = order_by_rerank(scored, rerank)
    _t_phases["scoring"] = int((perf_counter() - _t) * 1000)

    # --- Frontier portions (active): reorder by combiner / gate by wardens ---
    # Applied to the survivors BEFORE the limit slice so it shapes which make the cut.
    # Oracle ranking is on by default (#172); with every portion off this block is skipped.
    frontier_note: str | None = None
    combined = effective_strategy == RANKER_ORACLE_COMBINED
    ranking_explain: dict[str, Any] | None = {} if trace else None
    if scored and (tuning.enable_oracle_ranking or tuning.enable_warden_gate or combined):
        _t = perf_counter()
        # reranker_only: the reranked order is final; wardens gate it, the oracle blend does not
        # reorder it. oracle_combined: the combiner orders it (no residual blend); wardens gate.
        frontier_tuning = replace(tuning, enable_oracle_ranking=False) if rerank is not None else tuning
        frontier_kwargs: dict[str, Any] = {}
        if combined:
            frontier_kwargs["rerank_results"] = rerank_results
        if ranking_explain is not None:
            frontier_kwargs["explain"] = ranking_explain
        scored, frontier_note = await service._apply_frontier(
            query, namespace, scored, metadata_by_uuid, frontier_tuning,
            query_project=resolved_file_context_project, query_files=query_files,
            warden_status=guard_status, temporal=temporal, **frontier_kwargs,
        )
        _t_phases["frontier"] = int((perf_counter() - _t) * 1000)

    # The explicit future and historical qualifiers also apply when the optional Warden is off.
    scored = [
        replace(row, warden_label=WardenLabel.FUTURE, is_scalar_authority=False)
        if temporal_roles[row.uuid] is TemporalRole.FUTURE else (
            replace(row, warden_label=WardenLabel.HISTORICAL, is_scalar_authority=False)
            if row.warden_label is None and (
                temporal_roles[row.uuid] is TemporalRole.EXPIRED_WORLD
                # An explicit date admits withdrawn beliefs under the historical lens; they
                # come back as former beliefs, never as plain facts.
                or (temporal.cutoff is not None and temporal_roles[row.uuid] is TemporalRole.HISTORICAL)
            ) else row
        )
        for row in scored
    ]

    # Retain the default context budget for reranked calls with no explicit result limit.
    result_limit = min(limit, tuning.rerank_max_results) if rerank is not None and not limit_is_explicit else limit
    pending_fallback = service._pending_fallback_results(
        visible_pending_rows, preset, min(limit, result_limit + 1), include_session=include_session,
        session_id=session_id,
    )
    capped = result_limit < limit and len(pending_fallback) + len(scored) > result_limit
    pending_fallback = pending_fallback[:result_limit]
    scored_room = max(0, result_limit - len(pending_fallback))
    if rerank is not None:
        # #922: the cross-encoder must not cut a leading authority candidate; it displaces the
        # lowest-ranked other result. Leads are capped so search results keep at least half.
        # Advisory and history Views compete on rank.
        kept = _cut_keeping(scored, scored_room, _protected_leads(scored, scored_room))
        top_results = pending_fallback + kept
        # A verdict whose ranked candidate the cut removed is dropped, not reported as returned.
        # Consumers (context_builder, the packet query, API/MCP payloads) treat every verdict as
        # present evidence, so a marker would need each of them to learn it. Verdicts with no
        # ranked candidate (counted Views, unit R) are unaffected.
        ranked_uuids = {m.uuid for m in scored}
        cut_uuids = ranked_uuids - {m.uuid for m in kept}
        if cut_uuids:
            authority_layer[:] = [
                v for v in authority_layer
                if _verdict_candidate_uuid(v, ranked_uuids) not in cut_uuids
            ]
    else:
        top_results = pending_fallback + scored[:scored_room]
    warden_status.unchecked_pending = len(pending_fallback)

    # Signal when all candidates were below the similarity floor
    note = None
    if not scored and not pending_fallback and len(candidates) > 0:
        note = "No memories matched with sufficient relevance."
    elif not scored and pending_fallback and len(candidates) > 0:
        note = "Only pending (unprocessed) memories found; no enriched memories matched."
    if frontier_note:
        note = f"{note} | {frontier_note}" if note else frontier_note
    if rerank_note:
        note = f"{note} | {rerank_note}" if note else rerank_note
    if capped:
        cap_note = f"Reranking capped the default result limit at {result_limit}. Pass limit explicitly to request more."
        note = f"{note} | {cap_note}" if note else cap_note
    if search_error:
        warning = "Recall search backend failed; fallback results may be incomplete."
        note = f"{note} | {warning}" if note else warning
    if shared_note:
        note = f"{note} | {shared_note}" if note else shared_note

    # --- Temporal facts enrichment (POST-RANK) ---
    _t = perf_counter()
    fact_rows: list[dict[str, Any]] = []
    try:
        # Collect uuids of final results, excluding EPISODIC_PENDING
        result_uuids_for_facts = [
            r.uuid for r in top_results if r.memory_type != "EPISODIC_PENDING"
        ]
        if result_uuids_for_facts:
            fact_rows = await asyncio.to_thread(
                service.graph_adapter.fetch_temporal_facts, result_uuids_for_facts,
                namespace=namespace,
            )
            facts_by_uuid = _build_temporal_facts(
                fact_rows,
                temporal=temporal,
                replaced_last=tuning.enable_change_labels and temporal.cutoff is None,
                include_invalidated=include_invalidated or temporal.cutoff is not None,
                ended=tuning.enable_anchored_time_expiry,
                said_time=tuning.enable_fact_said_time,
            )
            enriched_results = []
            for sm in top_results:
                if sm.memory_type == "EPISODIC_PENDING":
                    enriched_results.append(sm)
                else:
                    facts = facts_by_uuid.get(sm.uuid, ())
                    enriched_results.append(replace(sm, temporal_facts=facts))
            top_results = enriched_results
            if namespace is not None and _inferred_self_on(service):
                top_results = label_and_collapse_self_tiers(
                    top_results,
                    anchored_uuid=self_uuid_for_namespace(namespace),
                    inferred_uuid=inferred_self_uuid_for_namespace(namespace),
                    replaced_apart=tuning.enable_change_labels and temporal.cutoff is None,
                )
    except Exception:  # degraded mode: log and continue with empty temporal_facts
        logger.exception("Temporal facts enrichment failed; continuing with empty facts")
    _t_phases["temporal_enrichment"] = int((perf_counter() - _t) * 1000)

    # --- Later values of what the text states (POST-RANK, label-only, #1672) ---
    if tuning.enable_change_labels:
        top_results, source_memories, change_note = await label_recall(
            change_reader, query, top_results, source_memories, fact_rows, namespace=scalar_scope,
            temporal=temporal, slot_similarity=_obs_slot_best_cosine, phases=_t_phases,
        )
        if change_note:
            note = f"{note} | {change_note}" if note else change_note

    # --- Provenance (POST-RANK, label-only) ---
    # One batched, namespace-filtered query says who recorded each Entity / fact edge / pending
    # episode. Best-effort: failure leaves provenance=None (no label) and never breaks recall.
    _t = perf_counter()
    try:
        provenance_uuids = [
            r.uuid for r in top_results
            if r.memory_type not in _NO_PROVENANCE_TYPES and r.view_kind is None
        ]
        if provenance_uuids:
            provenance_rows = await asyncio.to_thread(
                partial(
                    service.graph_adapter.fetch_result_provenance,
                    provenance_uuids, namespace=namespace,
                )
            )
            provenance_by_uuid = {
                row["uuid"]: derive_recall_provenance(row).to_dict()
                for row in provenance_rows
            }
            top_results = [
                replace(sm, provenance=provenance_by_uuid[sm.uuid])
                if sm.uuid in provenance_by_uuid else sm
                for sm in top_results
            ]
    except _PROGRAMMING_ERRORS:
        raise
    except Exception:  # recall must not break: leave provenance unset
        logger.exception("Result provenance enrichment failed; continuing without labels")
    _t_phases["provenance"] = int((perf_counter() - _t) * 1000)

    # --- Stale-anchor labeling (POST-RANK, label-only) ---
    # Enrich each result with stale metadata when the anchor file was changed
    # after the memory was anchored. Best-effort: failure leaves items unlabeled
    # (stale_anchor_info=None) and never breaks recall.
    _t = perf_counter()
    stale_rows: list[dict[str, Any]] = []
    try:
        stale_rows = await asyncio.to_thread(
            service.graph_adapter.stale_anchored_memories,
            project=file_context_project,
            limit=_STALE_ANCHOR_ROW_CAP,
            namespace=namespace,
            # #923: rows for the returned memories, not the 200 most recently dirtied anchors.
            memory_uuids=[sm.uuid for sm in top_results],
        )
        items: list[dict[str, Any]] = [{"uuid": sm.uuid} for sm in top_results]
        label_stale_anchors(items, stale_rows)
        top_results = [
            replace(sm, stale_anchor_info={k: v for k, v in item.items() if k != "uuid"})
            for sm, item in zip(top_results, items, strict=True)
        ]
    except Exception:
        logger.exception(
            "Stale-anchor labeling failed; continuing without stale labels"
        )
    _t_phases["stale_labeling"] = int((perf_counter() - _t) * 1000)

    # --- Stale-anchor verification enrichment (POST-LABEL) ---
    # Fetch the latest post-dirty receipts for every changed file of the stale
    # items, then show the file that most needs attention. Best-effort: failure
    # or absence leaves stale output unchanged and never breaks recall.
    _t = perf_counter()
    try:
        rows_by_memory = newest_row_per_file(stale_rows)
        stale_anchor_specs = [
            {
                "memory_uuid": sm.uuid,
                "path": str(row.get("path") or ""),
                "dirty_at": str(row.get("dirty_at") or ""),
            }
            for sm in top_results
            if (sm.stale_anchor_info or {}).get("stale_anchor") is True
            for row in rows_by_memory.get(sm.uuid, ())
        ]
        if stale_anchor_specs:
            verifications = await asyncio.to_thread(
                service.graph_adapter.latest_stale_anchor_verifications,
                stale_anchors=stale_anchor_specs,
            )
            if verifications:
                stale_uuids = {spec["memory_uuid"] for spec in stale_anchor_specs}
                top_results = [
                    replace(sm, stale_anchor_info=with_verification(
                        sm.stale_anchor_info or {}, rows_by_memory[sm.uuid], verifications,
                    ))
                    if sm.uuid in stale_uuids else sm
                    for sm in top_results
                ]
    except Exception:
        logger.exception(
            "Stale-anchor verification enrichment failed; continuing without verifications"
        )
    _t_phases["verification_enrichment"] = int((perf_counter() - _t) * 1000)

    # --- Post-recall updates ---
    _t = perf_counter()
    nodes_touched = 0
    if update_access:
        try:
            nodes_touched = await service._post_recall_updates(
                top_results, metadata_by_uuid, edge_index, namespace=namespace,
            )
        except Exception:
            logger.exception(
                "Post-recall access updates failed for %d results; returning results unchanged",
                len(top_results),
            )
    _t_phases["post_updates"] = int((perf_counter() - _t) * 1000)

    _t_phases["total"] = int((perf_counter() - _t_total) * 1000)
    logger.info(
        "recall latency breakdown query=%s preset=%s candidates=%d results=%d phases=%s",
        query_ref(query),
        preset.value,
        len(candidates),
        len(top_results),
        _t_phases,
    )

    retrieval_trace = None
    if scoring_trace is not None:
        # Shadow oracle/warden pass (observe-only): runs only when a trace is
        # requested and the flag is on, never changes `top_results`, and must never
        # break recall — any failure is logged and recorded, not propagated.
        assertion_shadow = None
        if tuning.enable_assertion_shadow and candidate_inputs:
            _t = perf_counter()
            try:
                assertion_shadow = await service._run_assertion_shadow(
                    query, namespace, candidate_inputs, metadata_by_uuid,
                    query_project=resolved_file_context_project,
                    query_files=query_files,
                    tuning=tuning,
                    temporal=temporal,
                )
                record_mcp_event(
                    kind="background",
                    operation="assertion_shadow",
                    payload={"query": query[:60], "candidates": len(candidate_inputs)},
                    result={
                        "admitted": assertion_shadow.admitted,
                        "flagged": assertion_shadow.flagged,
                        "refused": assertion_shadow.refused,
                        "intent": assertion_shadow.intent,
                    },
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=True,
                )
            except Exception as exc:  # observe-only: never break recall
                logger.error(
                    "Assertion shadow pass failed query=%s: %s",
                    query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
                )
                record_mcp_event(
                    kind="background",
                    operation="assertion_shadow",
                    payload={"query": query[:60], "candidates": len(candidate_inputs)},
                    result={"error": "assertion_shadow_failed"},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=False,
                )
        # FACET candidate-generation shadow (observe-only, default-off): what would
        # CandidateSource.FACET contribute over this pool? Never changes top_results;
        # any failure is logged + recorded, not propagated.
        facet_shadow = None
        if tuning.enable_facet_shadow and candidate_inputs:
            _t = perf_counter()
            try:
                shadow_pool = [str(c["uuid"]) for c in candidate_inputs]
                extra_pool = [uuid for uuid in shadow_pool if uuid not in facet_active_pool]
                extra_trace = (
                    await service._run_facet_pass(
                        query, namespace, extra_pool,
                        query_project=resolved_file_context_project, query_files=query_files,
                    )
                    if facet_active_trace is None or (
                        extra_pool and not isinstance(facet_active_trace, FacetReaderUnavailableTrace)
                    ) else None
                )
                facet_shadow = (
                    _facet_shadow_from_active(facet_active_trace, shadow_pool, extra_trace)
                    if facet_active_trace is not None else extra_trace
                )
                assert facet_shadow is not None  # an empty read still returns a trace
                record_mcp_event(
                    kind="background",
                    operation="facet_shadow",
                    payload={"pool": facet_shadow.pool},
                    result={"candidates": facet_shadow.candidates},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=not isinstance(facet_shadow, FacetReaderUnavailableTrace),
                    namespace=namespace,
                )
            except Exception as exc:  # observe-only: never break recall
                logger.error(
                    "Facet shadow pass failed query=%s: %s",
                    query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
                )
                record_mcp_event(
                    kind="background",
                    operation="facet_shadow",
                    payload={"candidates": len(candidate_inputs)},
                    result={"error": "facet_shadow_failed"},
                    duration_ms=int((perf_counter() - _t) * 1000),
                    success=False,
                    namespace=namespace,
                )
        # D0 view-reachability (trace-only, deterministic): where did the first
        # current View land in the shipped results? A View is query-sufficient
        # state, so its rank IS the delivered retrieval entropy for its query
        # class — no labels, no LLM. view_kind/view_current come from the
        # metadata already fetched; a superseded version never counts.
        from menhir.services.view_entropy import estimate_footprint_tokens

        view_reachability = None
        _walk_tokens = 0
        for _rank, _sm in enumerate(top_results, start=1):
            _walk_tokens += estimate_footprint_tokens(_sm.content or _sm.name)
            _meta = metadata_by_uuid.get(_sm.uuid) or {}
            if _meta.get("view_kind") and _meta.get("view_current") is not False:
                view_reachability = ViewReachability(
                    uuid=_sm.uuid,
                    view_kind=str(_meta["view_kind"]),
                    rank=_rank,
                    tokens_to_view=_walk_tokens,
                )
                # Emit telemetry for view-reachability outcomes (best-effort)
                try:
                    record_mcp_event(
                        kind="background",
                        operation="view_reachability",
                        payload={
                            "query": query[:60],
                            "namespace": namespace,
                            "view_kind": str(_meta["view_kind"]),
                            "rank": _rank,
                            "tokens_to_view": _walk_tokens,
                            "result_count": len(top_results),
                        },
                        success=True,
                    )
                except Exception:  # telemetry: never break retrieval
                    logger.exception("view_reachability event recording failed")
                break
        # Emit view_absent event when no current View surfaced
        if view_reachability is None:
            try:
                record_mcp_event(
                    kind="background",
                    operation="view_reachability",
                    payload={
                        "query": query[:60],
                        "namespace": namespace,
                        "result_count": len(top_results),
                    },
                    result={"view_absent": True},
                    success=True,
                )
            except Exception:  # telemetry: never break retrieval
                logger.exception("view_absent event recording failed")
        retrieval_trace = RetrievalTrace(
            query=query,
            preset=preset.value,
            total_ms=_t_phases["total"],
            phases=dict(_t_phases),
            candidates=list(scoring_trace.candidates),
            assertion_shadow=assertion_shadow,
            view_reachability=view_reachability,
            facet_shadow=facet_shadow,
            facet_active=facet_active_trace,
            rank_shadow_warning=rank_shadow_warning,
            ranking=build_ranking_rows(
                top_results, effective_strategy, rerank or {}, ranking_explain or {},
                tuning.oracle_role_weights,
            ),
        )

    _hints = [
        count_anchor_hint(query) if getattr(service, "anchored_count_hint", True) else None,
        _count_unavailable_note(service, query, namespace, authority_layer),
    ]
    # Additive entity-profile section (MENHIR_ENTITY_PROFILE_RECALL): profile the top typed
    # entities named by the ranked results. Flag-off -> no reads, `entity_profiles` stays None,
    # and the response is byte-identical. Best-effort: any failure leaves the section empty.
    entity_profiles: list[dict[str, Any]] | None = None
    if getattr(service, "entity_profile_recall_enabled", False) and top_results:
        from menhir.services.recall_entity_profiles import (
            build_recall_profiles,
            compact_payloads,
        )
        _profile_inputs = [
            _ProfileResult(
                uuid=row.uuid, memory_type=row.memory_type,
                metadata=metadata_by_uuid.get(row.uuid) or {},
            )
            for row in top_results
        ]
        _profiles = await build_recall_profiles(
            service.graph_adapter, _profile_inputs, namespace=namespace,
        )
        if _profiles:
            entity_profiles = compact_payloads(_profiles)
    return RecallResult(
        warden_status=warden_status if include_warden_status else None,
        warden_notice=warden_status.notice(),
        query=query,
        preset=preset.value,
        results=top_results,
        candidates_evaluated=len(candidates),
        nodes_touched=nodes_touched,
        note=note,
        search_error=search_error,
        trace=retrieval_trace,
        authority_layer=tuple(authority_layer) or None,
        source_memories=source_memories,
        query_hint=" ".join(h for h in _hints if h) or None,
        entity_profiles=entity_profiles,
    )
