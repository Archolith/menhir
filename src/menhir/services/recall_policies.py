"""Pure recall ranking, authority, and temporal policy helpers."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.services.ingest_service import IngestService

from menhir.domain.assertion_operations import (
    adjusts_value,
    approximates_value,
    is_known,
    sets_value,
)
from menhir.domain.models import FreshnessState, NodeScope, ProcessingState
from menhir.domain.truth.kinds import DIVERSITY_FAMILY as _FRONTIER_DIVERSITY_FAMILY
from menhir.domain.namespace import namespace_to_group_ids, stamped_namespace
from menhir.domain.recall import (
    CandidateData,
    QueryPreset,
    RecallResult,
    RetrievalScoreKind,
    ScalarAuthorityContributor,
    ScalarAuthorityVerdict,
    ScoredMemory,
    TemporalFact,
)
from menhir.domain.retrieval_tuning import (
    SOURCE_PRIORS,
    CandidateSource,
    RetrievalTuningConfig,
)
from menhir.domain.retrieval_trace_models import (
    AssertionShadowRow,
    AssertionShadowTrace,
    FacetShadowRow,
    FacetShadowTrace,
    RelevanceBreakdown,
    RetrievalTrace,
    ScoringTrace,
    ViewReachability,
)
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.services.hybrid_retrieval import FusionLane, weighted_rrf_multi

if TYPE_CHECKING:
    from menhir.core.bootstrap import UnavailableGraphitiClient
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry import record_mcp_event
from menhir.domain.utils import days_ago
from datetime import datetime
from menhir.domain.temporal import (
    RecallTemporalContext, TemporalRole, fact_edge_temporal, is_current_belief, iso8601_sort_key, parse_iso8601,
    temporal_fact_metadata, temporal_role,
)
from menhir.domain.value_change import compared_words, states_different_value
from menhir.services.scheduler_protocols import LifecycleServiceProtocol
from menhir.services.scoring_service import (
    GRAPHITI_RRF_DUAL_METHOD_MAX,
    MIN_SIMILARITY_THRESHOLD,
    ScoringService,
)

logger = logging.getLogger(__name__)


def _frontier_trace_enabled() -> bool:
    """MENHIR_FRONTIER_TRACE=1 logs the per-candidate warden admit/refuse breakdown
    at each frontier gating pass — the diagnostic for 'why did recall return empty'."""
    return os.getenv("MENHIR_FRONTIER_TRACE", "").strip().lower() in ("1", "true", "yes")


# Lenses for which fact-edge POINTER hydration fires. Fact edges are indexes INTO
# memory, not memories themselves: they earn their keep only on episodic/personal-
# recall queries ("what was the first issue I had"), where the answer is a lived past
# event. On a current/code query, unconditional edge-endpoint injection just displaces
# better node-search hits (measured -1/30 on the oracle slice), so gate it here.
_FACT_EDGE_POINTER_LENSES: frozenset[str] = frozenset({"historical"})

_ORACLE_RRF_SCORE_KINDS: frozenset[RetrievalScoreKind] = frozenset({
    RetrievalScoreKind.GRAPHITI_RRF,
    RetrievalScoreKind.WEIGHTED_RRF_NORMALIZED,
    RetrievalScoreKind.FACT_EDGE_RRF,
})


def _oracle_similarity(value: float, score_kind: RetrievalScoreKind | str | None) -> float:
    """Map a retrieval relevance score onto SemanticOracle's [0, 1] contract.

    Graphiti and Menhir weighted-RRF scores share a pinned [0, 2] ceiling. Passing
    them through SemanticOracle's generic clamp collapsed every value above 1.0 into
    a tie. Normalize only at this boundary; SOURCE_PRIOR is already [0, 1].
    """
    try:
        kind = score_kind if isinstance(score_kind, RetrievalScoreKind) else RetrievalScoreKind(score_kind)
    except (TypeError, ValueError):
        kind = RetrievalScoreKind.GRAPHITI_RRF
    normalized = value / GRAPHITI_RRF_DUAL_METHOD_MAX if kind in _ORACLE_RRF_SCORE_KINDS else value
    return max(0.0, min(1.0, normalized))


def _blend_oracle_order(
    scored: list[ScoredMemory],
    oracle_rank: dict[str, int],
    *,
    oracle_weight: float,
) -> list[ScoredMemory]:
    """Blend Oracle rank as a bounded reciprocal-rank residual over upstream rank.

    Candidates with an exact upstream ``final_score`` tie share the same upstream rank
    so the oracle breaks the tie instead of list order (#1039).
    """
    if oracle_weight <= 0.0:
        return scored
    score_rank: dict[str, int] = {}
    list_pos: dict[str, int] = {}
    prev_score: float | None = None
    current_rank = 0
    for pos, candidate in enumerate(scored):
        list_pos[candidate.uuid] = pos
        cand_score = getattr(candidate, "final_score", None)
        if cand_score is None or prev_score is None or cand_score != prev_score:
            current_rank = pos
            prev_score = cand_score
        score_rank[candidate.uuid] = current_rank
    missing_oracle_rank = len(oracle_rank)

    def fused(candidate: ScoredMemory) -> tuple[float, int, int]:
        base = score_rank[candidate.uuid]
        oracle = oracle_rank.get(candidate.uuid, missing_oracle_rank)
        score = (1.0 / (1 + base)) + oracle_weight * (1.0 / (1 + oracle))
        return (-score, oracle, list_pos[candidate.uuid])

    return sorted(scored, key=fused)


def _query_wants_history(query_text: str, *, enabled: bool = True) -> bool:
    """True when the query resolves to a history-wanting lens, using the same
    deterministic classifier the AssertionPipeline uses (query_intent -> lens). This
    gates fact-edge pointer hydration to episodic/personal-recall queries only."""
    from menhir.domain.query_intent import classify_intent
    from menhir.domain.intent_affinity import task_intents_to_lens

    if not enabled:
        return False
    hits, _ = classify_intent(query_text)
    return task_intents_to_lens([h.intent for h in hits]) in _FACT_EDGE_POINTER_LENSES


def _authority_contributors(payload: dict[str, Any]) -> tuple[ScalarAuthorityContributor, ...]:
    """Hydrate the stable public contributor contract from repository dictionaries."""
    return tuple(
        _hydrate_contributor(row)
        for row in payload.get("contributors", [])
        if row.get("assertion_id")
    )


def _hydrate_contributor(row: dict[str, Any]) -> ScalarAuthorityContributor:
    from menhir.services.occurrence_event_time import contributor_occurrence_timing

    operation = str(row.get("operation") or "")
    valid_at = str(row["valid_at"]) if row.get("valid_at") is not None else None
    stated_span = str(row.get("stated_span") or "")
    extra = contributor_occurrence_timing(row)
    return ScalarAuthorityContributor(
        assertion_id=str(row.get("assertion_id") or ""),
        relation=str(row.get("relation") or "CONTRIBUTOR"),
        operation=operation,
        value=row.get("value"),
        stated_span=stated_span,
        valid_at=valid_at,
        evidence_tier=(
            str(row["evidence_tier"]) if row.get("evidence_tier") is not None else None),
        episode_uuid=(
            str(row["episode_uuid"]) if row.get("episode_uuid") is not None else None),
        **extra,
    )

# Source priors now live in domain/retrieval_tuning.py (SOURCE_PRIORS), keyed by
# CandidateSource. These module-level names are kept as readable aliases for the
# long-standing injected priors.
FILE_LINKED_BASELINE_SIMILARITY = SOURCE_PRIORS[CandidateSource.FILE_LINKED]


def _select_candidate_content(meta: dict[str, object], *, preset: QueryPreset) -> str | None:
    """Choose the cheapest useful text payload for retrieval results by preset."""
    summary = meta.get("summary")
    content = meta.get("content")
    if preset == QueryPreset.KNOWLEDGE:
        chosen = summary or content
    else:
        chosen = content or summary
    return str(chosen) if chosen else None


def _filter_to_current_beliefs(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Filter facts eligible for current assertion; world and belief end dates differ."""

    ctx = RecallTemporalContext.capture()
    return [r for r in rows if is_current_belief(fact_edge_temporal(r, ctx), now=ctx.now)]


_FACT_SLOTS = 5
#: Replaced facts shown by default, in slots that no current fact needs (#1672).
DEFAULT_REPLACED_FACTS = 2


def replaced_fact_texts(
    rows: list[dict[str, object]], *, temporal: RecallTemporalContext,
) -> dict[str, set[str]]:
    """Per memory, the fact texts that only replaced facts state; a text said again since is not one."""
    texts: dict[str, dict[bool, set[str]]] = {}
    for row in rows:
        replaced = temporal_role(fact_edge_temporal(row, temporal), context=temporal) is TemporalRole.HISTORICAL
        by_state = texts.setdefault(str(row.get("node_uuid") or ""), {True: set(), False: set()})
        by_state[replaced].add(" ".join(str(row.get("fact") or "").split()))
    return {uuid: by_state[True] - by_state[False] for uuid, by_state in texts.items()}


def _same_wording(a: object, b: object) -> bool:
    """Whether two facts differ only in case, punctuation or articles, as a user's fact and an agent's do."""
    first, second = (
        [w for w in str(text or "").lower().replace(",", " ").rstrip(" .!").split() if w not in ("the", "a", "an")]
        for text in (a, b))
    return first == second


def _fact_content_key(row: dict[str, object]) -> tuple[str, ...]:
    """Deterministic tie-break for fact rows that share created_at (#1161)."""
    return tuple(
        str(row.get(k) or "") for k in ("fact", "said_at", "valid_at", "invalid_at", "expired_at")
    )


def _build_temporal_facts(
    rows: list[dict[str, object]],
    *,
    ended: bool = False,
    now: datetime | None = None,
    said_time: bool = True,
    temporal: RecallTemporalContext | None = None,
    include_invalidated: bool = True,
    replaced_last: bool = False,
) -> dict[str, tuple[TemporalFact, ...]]:
    """Group fact-edge rows by node_uuid, cap to 5 most recent, and build TemporalFact tuples.

    Sorts by created_at DESC (None last), caps to 5 most recent per node,
    and assigns temporal_role based on whether expired_at is None. A fact whose replacement
    starts later stays current until then.
    With ``replaced_last`` (#1672) replaced facts come after the others, and without
    ``include_invalidated`` up to `DEFAULT_REPLACED_FACTS` of them fill slots that are left free, so
    they never cost another fact its place.
    With ``ended`` (MENHIR_ANCHORED_TIME_RESOLVER) an unexpired fact whose own end (invalid_at)
    is at or before ``now`` is "ended": still believed, no longer true in the world.
    Returns a dict mapping node_uuid -> tuple of TemporalFact.
    """
    ctx = temporal or RecallTemporalContext.capture(now=now)
    by_uuid: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        node_uuid = str(row.get("node_uuid") or "")
        if node_uuid:
            by_uuid.setdefault(node_uuid, []).append(row)

    result: dict[str, tuple[TemporalFact, ...]] = {}
    for node_uuid, fact_rows in by_uuid.items():
        # #1161: sort by content first; the stable descending instant sort preserves
        # that order on ties and puts all unknown timestamps last.
        by_content = sorted(fact_rows, key=_fact_content_key)
        sorted_rows = sorted(by_content, key=lambda r: iso8601_sort_key(r.get("created_at")), reverse=True)
        # Invalid rows must not consume the cap and crowd out independently valid facts.
        facts: list[TemporalFact] = []
        replaced: list[TemporalFact] = []
        for row in sorted_rows:
            if len(facts) + (len(replaced) if include_invalidated else 0) == _FACT_SLOTS:
                break
            stamps = temporal_fact_metadata(row)
            role = temporal_role(fact_edge_temporal(row, ctx), context=ctx)
            if role in (TemporalRole.INVALID_BOUNDS, TemporalRole.NOT_YET_KNOWN, TemporalRole.NOT_YET_VALID):
                continue
            if ctx.world_only and ctx.cutoff is not None and role is TemporalRole.EXPIRED_WORLD:
                continue  # A retained sibling edge may still be valid at the same cutoff.
            if role is TemporalRole.HISTORICAL and not include_invalidated and (
                not replaced_last or len(replaced) == DEFAULT_REPLACED_FACTS
                or any(_same_wording(row.get("fact"), shown.fact) for shown in replaced)
            ):
                continue
            is_current = role in (TemporalRole.CURRENT, TemporalRole.UNKNOWN, TemporalRole.EXPIRED_WORLD)
            label = {
                TemporalRole.CURRENT: "current_belief", TemporalRole.UNKNOWN: "current_belief",
                TemporalRole.HISTORICAL: "superseded_belief",
                TemporalRole.EXPIRED_WORLD: "ended" if ended else "expired_world",
                TemporalRole.FUTURE: "future",
            }[role]
            fact = TemporalFact(
                fact=row.get("fact"),
                valid_at=row.get("valid_at"),
                invalid_at=row.get("invalid_at"),
                created_at=row.get("created_at"),
                expired_at=stamps.expired_at,
                is_current_belief=is_current,
                temporal_role=label,
                # Drop a trailing zone id like [UTC] (Neo4j toString).
                said_at=(str(row.get("said_at")).split("[", 1)[0].strip()
                         if said_time and row.get("said_at") else None),
                unrequested=role is TemporalRole.HISTORICAL and not include_invalidated,
            )
            (replaced if replaced_last and role is TemporalRole.HISTORICAL else facts).append(fact)
        if not include_invalidated:  # Said again since: the current fact is enough.
            replaced = [old for old in replaced if not any(_same_wording(old.fact, fact.fact) for fact in facts)]
        result[node_uuid] = tuple([*facts, *replaced][:_FACT_SLOTS])
    return result


_TIER_FACT_TOKEN = re.compile(r"[a-z0-9]+")
# Anchored binding writes "user" where inferred binding writes "the user"; articles never decide.
_TIER_FACT_IGNORED = frozenset({"a", "an", "the"})


def _tier_fact_tokens(text: object) -> frozenset[str]:
    if not isinstance(text, str):
        return frozenset()
    return frozenset(t for t in _TIER_FACT_TOKEN.findall(text.casefold()) if t not in _TIER_FACT_IGNORED)


def _tier_facts_match(a: frozenset[str], b: frozenset[str]) -> bool:
    if not a or not b:
        return False
    return a == b or len(a & b) / len(a | b) > 0.8


def _not_held_now(fact: TemporalFact) -> str | None:
    """``superseded_belief`` or ``future`` for a fact that does not hold now, else None."""
    return fact.temporal_role if fact.temporal_role in ("superseded_belief", "future") else None


def label_and_collapse_self_tiers(
    results: list[ScoredMemory], *, anchored_uuid: str, inferred_uuid: str, replaced_apart: bool = True,
) -> list[ScoredMemory]:
    """Label the two self entities by tier and collapse cross-tier duplicate facts.

    An inferred fact is dropped only when a near-duplicate anchored fact is visible on the
    anchored item of the same result, which is then marked ``corroborated``. Facts that state
    different values are not duplicates, however long the text they share (#1908). With ``replaced_apart``
    (#1672) a replaced or not yet started fact is never a duplicate of one that holds, however alike they read
    ("has 20 coins", "has 37 coins"). Recall-time only.
    """
    anchored_idx = next((i for i, sm in enumerate(results) if sm.uuid == anchored_uuid), None)
    inferred_idx = next((i for i, sm in enumerate(results) if sm.uuid == inferred_uuid), None)
    if anchored_idx is None and inferred_idx is None:
        return results
    out = list(results)
    if anchored_idx is not None:
        out[anchored_idx] = replace(out[anchored_idx], self_tier="anchored")
    if inferred_idx is None:
        return out
    inferred = out[inferred_idx]
    if anchored_idx is None:
        out[inferred_idx] = replace(inferred, self_tier="inferred")
        return out
    anchored_facts = list(out[anchored_idx].temporal_facts)
    anchored_tokens = [_tier_fact_tokens(tf.fact) for tf in anchored_facts]
    kept: list[TemporalFact] = []
    for tf in inferred.temporal_facts:
        tokens = _tier_fact_tokens(tf.fact)
        hits = [
            i for i, a in enumerate(anchored_tokens)
            if _tier_facts_match(tokens, a)
            and not states_different_value(
                compared_words(tf.fact), compared_words(anchored_facts[i].fact))
            and not (replaced_apart and _not_held_now(anchored_facts[i]) != _not_held_now(tf))
        ]
        if not hits:
            kept.append(tf)
            continue
        for i in hits:
            anchored_facts[i] = replace(anchored_facts[i], corroborated=True)
    out[anchored_idx] = replace(out[anchored_idx], temporal_facts=tuple(anchored_facts))
    out[inferred_idx] = replace(inferred, self_tier="inferred", temporal_facts=tuple(kept))
    return out


def _scalar_history_records_change(history_view: dict[str, object]) -> bool:
    """True when a scalar_history View records an actual change: a non-absolute entry, or more
    than one distinct absolute value. A slot that only restates one value is not history and
    must not take an advisory recall slot (#243). Truncated payloads count as changing."""
    if int(history_view.get("omitted_entry_count") or 0) > 0:
        return True
    values: set[str] = set()
    for entry in history_view.get("entries") or []:
        operation = str(entry.get("operation") or "").strip().lower()
        if not is_known(operation):
            continue  # an unrecognised entry is neither a change nor a value
        if not (sets_value(operation) or approximates_value(operation)):
            return True
        # A hedge is a value statement: restating "about 1300" alone is not a change.
        values.add(str(entry.get("value")).strip().casefold())
    return len(values) > 1


def _scalar_history_has_occurrences(history_view: dict[str, object]) -> bool:
    """True when a stored scalar_history View lists counting-lane occurrence rows: parsed
    `operation_counts` (fetch_scalar_history) or raw `sh_op_counts` JSON (candidate metadata).
    Such a View was built with counting on; with counting off it is stale and hidden."""
    counts = history_view.get("operation_counts")
    if isinstance(counts, dict) and counts.get("occurrence"):
        return True
    return '"occurrence"' in str(history_view.get("sh_op_counts") or "")


def _scalar_history_evidence_days_ago(history_view: dict[str, object]) -> float:
    """Days since the View's newest entry (source time), for the recency term. An advisory row
    has no access record, so it must not get the just-accessed bonus (#243)."""
    raw = history_view.get("last_valid_at")
    if isinstance(raw, str):
        # parse_iso8601 strips Neo4j's toString() "[UTC]" suffix, which fromisoformat rejects (S3.6.2/F06).
        raw = parse_iso8601(raw)
    return days_ago(raw)


def _render_scalar_history_content(history_view: dict[str, object]) -> str:
    """Render a parsed scalar_history View into advisory recall content.

    Format:
      Advisory scalar history — {attribute} ({scope}) — not an absolute current total
      • {valid_at}: {value} ({operation}) — "{stated_span}"
      ...
      Latest: {value} at {date} ({operation}, not absolute)

    Uses source/world time (valid_at) exclusively — never recorded/ingest time.
    Never sums deltas. Never converts the latest delta to an absolute.
    """
    attr = str(history_view.get("attribute") or "value")
    scope = str(history_view.get("scope") or "")
    op_counts = history_view.get("operation_counts") or {}
    entries = history_view.get("entries") or []
    subject = str(history_view.get("subject") or "user")

    delta_only = all(adjusts_value(o) for o in op_counts)
    scope_txt = f" ({scope})" if scope else ""

    lines: list[str] = []
    # Header with advisory disclaimer.
    header = f"Advisory scalar history — {subject}'s {attr}{scope_txt}"
    if delta_only:
        header += " — not an absolute current total"
    lines.append(header)

    # Entries: chronological, operation + value + source-time + original wording.
    for entry in entries:
        valid_at = str(entry.get("valid_at") or "")[:10]
        operation = str(entry.get("operation") or "")
        value = entry.get("value")
        stated_span = str(entry.get("stated_span") or "").strip()

        prefix = "+" if adjusts_value(operation) else "about " if approximates_value(operation) else ""
        val_str = f"{prefix}{value}" if value is not None else "?"
        entry_line = f"  {valid_at}: {val_str} ({operation})"
        if stated_span:
            entry_line += f' — "{stated_span}"'
        lines.append(entry_line)

    # Latest entry summary.
    if entries:
        latest = entries[-1]
        lval = latest.get("value")
        ldate = str(latest.get("valid_at") or "")[:10]
        lop = str(latest.get("operation") or "")
        if approximates_value(lop) and lval is not None:
            lval = f"about {lval}"
        qualifier = ", not absolute" if delta_only else ""
        lines.append(f"Latest: {lval} at {ldate} ({lop}{qualifier})")

    return "\n".join(lines)
