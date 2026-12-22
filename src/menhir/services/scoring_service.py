"""Scoring service — pure computation, no I/O."""

from __future__ import annotations

import math
from dataclasses import dataclass
from numbers import Real

from menhir.domain.memory_types import get_policy
from menhir.domain.recall import (
    CandidateData,
    PRESET_WEIGHTS,
    QueryPreset,
    ScoredMemory,
)
from menhir.domain.retrieval_tuning import (
    CandidateSource,
    FLOOR_EXEMPT_SOURCES,
    GRAPHITI_RRF_DUAL_METHOD_MAX as GRAPHITI_RRF_DUAL_METHOD_MAX,
    MIN_SIMILARITY_THRESHOLD,
)
from menhir.domain.retrieval_trace_models import (
    CandidateTrace,
    RelevanceBreakdown,
    ScoringTrace,
)


def _record_floored(trace: ScoringTrace, floored: list[CandidateData]) -> None:
    """Append floored (dropped-before-scoring) candidates to an R0 trace.

    Floored candidates carry similarity + source + survived_floor=False only;
    score_parts/final_score/rank stay None because they were never scored.
    """
    for c in floored:
        trace.candidates.append(
            CandidateTrace(
                uuid=c.uuid,
                source=c.source,
                similarity=_neutral_similarity(c.similarity),
                survived_floor=False,
                bm25_rank=c.bm25_rank,
                cosine_rank=c.cosine_rank,
                contributing_sources=c.contributing_sources,
                content_rank=c.content_rank,
                content_cosine=c.content_cosine,
            )
        )


def _score_order_key(s: ScoredMemory) -> tuple[float, str, float, str, str, str]:
    """Rank order: final score DESC, then retrieval score DESC, then name/content/uuid (#1161).

    Retrieval scores are on different scales per kind (RRF up to 2.0, priors in [0, 1]), so they
    are compared only within one kind; across kinds a tie falls to the kind name, then content.
    """
    kind = s.retrieval_score_kind
    return (
        -s.final_score,
        str(getattr(kind, "value", kind) or ""),
        -_safe_float(s.retrieval_score if s.retrieval_score is not None else 0.0),
        s.name or "",
        s.content or "",
        s.uuid,
    )


def _safe_float(value: float, fallback: float = 0.0) -> float:
    """Coerce NaN/Inf to a safe fallback."""
    if math.isnan(value) or math.isinf(value):
        return fallback
    return value


def _finite_similarity(value: object) -> float | None:
    """Only finite numeric similarities are meaningful at the scoring boundary."""
    if not isinstance(value, Real):
        return None
    try:
        numeric = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) else None


def _neutral_similarity(value: object) -> float:
    numeric = _finite_similarity(value)
    return 0.0 if numeric is None else numeric


def _conflict_signal(candidate: CandidateData) -> float:
    if not candidate.has_conflict:
        return 0.0
    status = candidate.conflict_status
    return 1.0 if isinstance(status, str) and status.casefold() == "unresolved" else 0.5


def _scoring_pools(
    candidates: list[CandidateData], min_similarity: float, reranked_uuids: frozenset[str] | None,
    *, collect_rejected: bool,
) -> tuple[list[CandidateData], list[CandidateData], list[CandidateData]]:
    # NaN means "no usable threshold" and falls back to the default. +inf would reject
    # everything and is a caller error. -inf remains an explicit advanced floor override.
    if math.isnan(min_similarity):
        min_similarity = MIN_SIMILARITY_THRESHOLD
    elif min_similarity == math.inf:
        raise ValueError("min_similarity must not be positive infinity")
    # Filter out vector candidates with negligible similarity before scoring.
    # This prevents "best of bad options" results for off-topic queries.
    # Floor-exempt sources (BM25/pending/file-linked/...) survive regardless:
    # their relevance is provenance, not cosine similarity.
    def _has_independent_support(candidate: CandidateData) -> bool:
        # FACET attached to a VECTOR row only reranks that vector hit. It is
        # not an independent retrieval source. A rerank logit is not either.
        independent_sources = FLOOR_EXEMPT_SOURCES - {CandidateSource.FACET}
        return candidate.source in independent_sources or bool(
            candidate.contributing_sources & independent_sources
        )

    def _passes_floor(candidate: CandidateData) -> bool:
        similarity = _finite_similarity(candidate.similarity)
        if similarity is None:
            return _has_independent_support(candidate)
        return (
            (reranked_uuids is not None and candidate.uuid in reranked_uuids)
            or candidate.source in FLOOR_EXEMPT_SOURCES
            or similarity >= min_similarity
        )

    # R0 trace (opt-in): record floored candidates before they are dropped.
    # When trace is None this list is empty and the path is unchanged.
    # Reranked calls historically normalized prominence over the entire pool,
    # including dropped tails. Preserve that scale even when the head is empty.
    full_pool = [
        c for c in candidates if _finite_similarity(c.similarity) is not None or _has_independent_support(c)
    ] if reranked_uuids is not None else candidates
    kept: list[CandidateData] = []
    rejected: list[CandidateData] = []
    for candidate in candidates:
        if _passes_floor(candidate):
            kept.append(candidate)
        elif collect_rejected:
            rejected.append(candidate)
    return kept, rejected, full_pool if reranked_uuids is not None else kept


@dataclass
class ScoringService:
    """Applies the relevance formula to candidate metadata and returns ranked results."""

    def score_candidates(
        self,
        candidates: list[CandidateData],
        preset: QueryPreset,
        *,
        min_similarity: float = MIN_SIMILARITY_THRESHOLD,
        trace: ScoringTrace | None = None,
        reranked_uuids: frozenset[str] | None = None,
    ) -> list[ScoredMemory]:
        candidates, floored, edge_pool = _scoring_pools(
            candidates, min_similarity, reranked_uuids, collect_rejected=trace is not None,
        )
        if not candidates:
            if trace is not None:
                _record_floored(trace, floored)
            return []

        alpha, beta, gamma, delta = PRESET_WEIGHTS[preset]

        max_log_edge = max(
            (math.log(1 + max(0, c.edge_count)) for c in edge_pool),
            default=0.0,
        )
        max_log_edge = _safe_float(max_log_edge)

        scored_rows: list[tuple[ScoredMemory, CandidateData]] = []
        for c in candidates:
            policy = get_policy(c.memory_type)
            recency_lambda = policy.scoring_recency_lambda
            type_boost = policy.scoring_boost

            similarity = _neutral_similarity(c.similarity)
            # A future timestamp has full recency, but cannot exponentiate a negative age.
            days_ago = max(0.0, _safe_float(c.last_accessed_days_ago))
            adj_raw = _safe_float(c.adjacency_score)

            recency = math.exp(-recency_lambda * days_ago)
            recency = max(0.0, min(1.0, recency))

            raw_prominence = math.log(1 + max(0, c.edge_count))
            raw_prominence = _safe_float(raw_prominence)
            prominence = raw_prominence / max_log_edge if max_log_edge > 0 else 0.0

            adjacency = max(0.0, min(1.0, adj_raw))

            # Conflict boost: 1.0 if this node is actively in an unresolved conflict,
            # 0.5 if conflict exists but resolved/auto-resolved, 0.0 otherwise.
            conflict_signal = _conflict_signal(c)

            relevance = (
                similarity
                + alpha * adjacency
                + beta * recency
                + gamma * prominence
                + delta * conflict_signal
                + type_boost
            )

            breakdown = RelevanceBreakdown(
                semantic_similarity=similarity,
                adjacency_bonus=adjacency,
                recency_bonus=recency,
                prominence_bonus=prominence,
                conflict_bonus=conflict_signal,
                type_boost=type_boost,
                preset=preset.value,
                alpha=alpha,
                beta=beta,
                gamma=gamma,
                delta=delta,
            )

            result = ScoredMemory(
                uuid=c.uuid,
                name=c.name,
                content=c.content,
                scope=c.scope,
                memory_type=c.memory_type,
                final_score=relevance,
                breakdown=breakdown,
                retrieval_score=(
                    _safe_float(c.retrieval_score)
                    if c.retrieval_score is not None
                    else similarity
                ),
                retrieval_score_kind=c.retrieval_score_kind,
                is_superseded_view=c.is_superseded_view,
                view_kind=c.view_kind,
                status=c.status,
                artifact_status=c.artifact_status,
                superseded_by=c.superseded_by,
                needs_review=c.needs_review,
                review_reason=c.review_reason,
                review_flagged_at=c.review_flagged_at,
                verifier_evidence=c.verifier_evidence,
                is_scalar_authority=c.is_scalar_authority,
            )
            scored_rows.append((result, c))

        # #1161: equal final scores fall back to the retrieval score, then to content-stable keys,
        # so the order never depends on upstream arrival order or a random uuid.
        scored_rows.sort(key=lambda row: _score_order_key(row[0]))

        if trace is not None:
            # The same UUID can appear in multiple rows; keep each row's metadata attached.
            for rank, (s, c) in enumerate(scored_rows):
                trace.candidates.append(
                    CandidateTrace(
                        uuid=s.uuid,
                        source=c.source,
                        similarity=_neutral_similarity(c.similarity),
                        survived_floor=True,
                        score_parts=s.breakdown,
                        final_score=s.final_score,
                        rank=rank,
                        bm25_rank=c.bm25_rank,
                        cosine_rank=c.cosine_rank,
                        contributing_sources=c.contributing_sources,
                        content_rank=c.content_rank,
                        content_cosine=c.content_cosine,
                    )
                )
            _record_floored(trace, floored)

        return [result for result, _candidate in scored_rows]
