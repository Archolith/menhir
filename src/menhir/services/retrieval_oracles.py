"""Cheap retrieval oracles (R6) — the menhir port, consuming the domain producers.

Each oracle reads ONE class of evidence over a prefetched candidate snapshot and returns an
OracleResult (evidence, never final truth). All are stateless, pure, read-only — so the
OracleExecutor (R4) reduces them deterministically.

The menhir difference from the bench prototype: the temporal and scope oracles CONSUME the
existing domain producers rather than re-deriving the rules — TemporalOracle uses
`domain/temporal.py` (the one supersession/validity producer) and ScopeOracle uses
`domain/scope.py`. This is the ladder's "one producer, many consumers" rule: the oracle that
*ranks* uses the same classification the Warden that *decides* uses, so they cannot drift.

The cheap set: Semantic (lexical stand-in, real-embedder seam), Structure (file/symbol/test
overlap), Scope (domain/scope), Temporal (domain/temporal), Evidence (provenance strength).
"""

from __future__ import annotations

import math
from typing import Protocol

from menhir.domain.artifact_role import derive_content_role
from menhir.domain.intent_affinity import affinity_to_weight, resolve_affinity
from menhir.domain.metadata_strings import metadata_strings
from menhir.domain.oracles import (
    CandidateMemory,
    OraclePolarity,
    OracleResult,
    OracleTarget,
    QueryContext,
    RetrievalOracle,
)
from menhir.domain.query_intent import IntentConfidence
from menhir.domain.temporal_lens import TemporalLens
from menhir.domain.scope import MemoryScope, scope_conflict, scope_shared
from menhir.domain.temporal import TemporalRole, temporal_fact_metadata, temporal_role
from menhir.domain.truth.kinds import DEFAULT_EVIDENCE_KIND_REGISTRY


def _tokens(text: str) -> set[str]:
    return {t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if len(t) > 1}


def _overlap_coefficient(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


class SemanticScorer(Protocol):
    """Query<->candidate text similarity in [0, 1]. The real-embedder seam."""

    name: str

    def similarity(self, query_text: str, candidate_text: str) -> float: ...


class LexicalSemanticScorer:
    """Deterministic lexical-overlap stand-in. Swap a real embedder before quoting numbers."""

    name = "lexical_stub"

    def similarity(self, query_text: str, candidate_text: str) -> float:
        return _overlap_coefficient(_tokens(query_text), _tokens(candidate_text))


class SemanticOracle:
    name = "semantic"
    source_family = "semantic"

    def __init__(self, scorer: SemanticScorer | None = None) -> None:
        self.scorer = scorer or LexicalSemanticScorer()

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        # Prefer a precomputed real similarity (e.g. the recall path's cosine from vector
        # search) when the caller injects it into metadata; otherwise fall back to the
        # text scorer (lexical stub or an injected embedder). This lets the combiner rank
        # on the SAME embedding signal ScoringService uses instead of lexical overlap.
        precomputed = candidate.metadata.get("similarity")
        raw = precomputed if precomputed is not None else self.scorer.similarity(query.text, candidate.content)
        try:
            sim = float(raw)
        except (TypeError, ValueError, OverflowError):
            sim = math.nan
        if not math.isfinite(sim):
            return OracleResult.neutral(self.name, note="invalid similarity", source_family=self.source_family)
        sim = max(0.0, min(1.0, sim))
        source = "precomputed_similarity" if precomputed is not None else "lexical_overlap"
        note = f"{source}={sim:.2f}"
        return OracleResult(
            oracle=self.name, probability=sim, confidence=1.0,
            polarity=OraclePolarity.SUPPORT if sim > 0 else OraclePolarity.NEUTRAL,
            target=OracleTarget.RELEVANCE, source_family=self.source_family,
            note=note,
        )


class StructureOracle:
    """File/symbol/test overlap — structural relevance independent of wording.

    File anchors are hydrated in recall. Symbols/tests are opt-in QueryContext inputs
    for callers with those snapshots; no separate production hydration is implied."""

    name = "structure"
    source_family = "structure"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        q = set(query.files) | set(query.symbols) | set(query.tests)
        c = {
            item
            for key in ("files", "symbols", "tests")
            for item in metadata_strings(candidate.metadata.get(key))
        }
        score = _overlap_coefficient(q, c) if q and c else 0.0
        return OracleResult(
            oracle=self.name, probability=score, confidence=1.0,
            polarity=OraclePolarity.SUPPORT if score > 0 else OraclePolarity.MISSING,
            target=OracleTarget.RELEVANCE, source_family=self.source_family,
            note=f"structure_overlap={score:.2f}",
        )


class ScopeOracle:
    """Repo/branch/project/namespace agreement — consumes domain/scope.scope_conflict."""

    name = "scope"
    source_family = "scope"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        q_scope = MemoryScope(repo=query.repo, project=query.project, branch=query.branch, namespace=query.namespace)
        c_scope = MemoryScope.from_candidate_metadata(candidate.metadata)
        conflict, dims = scope_conflict(q_scope, c_scope)
        if conflict:
            return OracleResult(
                oracle=self.name, probability=1.0, confidence=1.0,
                polarity=OraclePolarity.CONTRADICT, target=OracleTarget.SCOPE,
                source_family=self.source_family, note=f"scope_conflict={','.join(dims)}",
            )
        # no conflict: SUPPORT if any scope dimension was shared, else MISSING.
        shared = scope_shared(q_scope, c_scope)
        return OracleResult(
            oracle=self.name, probability=1.0 if shared else 0.0,
            confidence=1.0 if shared else 0.5,
            polarity=OraclePolarity.SUPPORT if shared else OraclePolarity.MISSING,
            target=OracleTarget.SCOPE, source_family=self.source_family,
            note="scope_match" if shared else "no_shared_scope",
        )


class TemporalOracle:
    """Currentness/historicality — consumes domain/temporal.temporal_role (the one producer).

    Builds a FactTemporal from the candidate's bitemporal metadata and routes the role to a
    target by intent. Timestamp-backed roles are direct; a missing anchor has reduced
    directness. Node-level supersession is HISTORICALITY support for the admission label.
    The ANY lens uses that same label for past evidence, without a historical ranking boost."""

    name = "temporal"
    source_family = "temporal"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        m = candidate.metadata
        fact = temporal_fact_metadata(m)
        role = temporal_role(
            fact, as_of=query.as_of_time, check_known_at=not query.as_of_world_only, context=query.temporal,
        )
        directness = 1.0 if (fact.valid_at or fact.invalid_at or fact.expired_at or fact.created_at) else 0.5
        intent = query.intent
        meta = self.source_family

        if role in (TemporalRole.INVALID_BOUNDS, TemporalRole.FUTURE):
            return OracleResult.neutral(self.name, note=role.value)
        if role is TemporalRole.NOT_YET_KNOWN:
            return OracleResult(oracle=self.name, probability=1.0, confidence=1.0,
                                polarity=OraclePolarity.CONTRADICT, target=OracleTarget.CURRENTNESS,
                                directness=directness, source_family=meta, note="learned_after_as_of (anachronism)",
                                historical_boost_eligible=False)
        if role is TemporalRole.NOT_YET_VALID:
            return OracleResult(oracle=self.name, probability=0.9, confidence=0.9,
                                polarity=OraclePolarity.CONTRADICT, target=OracleTarget.CURRENTNESS,
                                directness=directness, source_family=meta, note="not_yet_valid_at_as_of",
                                historical_boost_eligible=False)
        # Node-level supersession (Entity row or all same-tenant fact edges belief-expired)
        # is flagged historical, not refused.
        node_superseded = (
            bool(m.get("superseded_by"))
            or str(m.get("artifact_status") or "").lower() == "historical"
            or bool(m.get("all_facts_expired"))
        )
        if (node_superseded and fact.expired_at is None
                and role not in (TemporalRole.HISTORICAL, TemporalRole.EXPIRED_WORLD)):
            return OracleResult(oracle=self.name, probability=1.0, confidence=0.9,
                                polarity=OraclePolarity.SUPPORT, target=OracleTarget.HISTORICALITY,
                                directness=1.0, source_family=meta,
                                note={
                                    TemporalLens.HISTORICAL: "node_superseded_answers_historical",
                                    TemporalLens.ANY: "node_superseded_for_drift_check",
                                }.get(intent, "node_superseded_under_current_intent"))
        if role in (TemporalRole.HISTORICAL, TemporalRole.EXPIRED_WORLD):
            if intent in (TemporalLens.HISTORICAL, TemporalLens.ANY):
                # ANY ranks by relevance, not historicality. This signal labels old evidence
                # without turning it into a current assertion or weakening other guards.
                note = ("superseded_for_drift_check" if intent == TemporalLens.ANY
                        else "superseded_answers_historical")
                return OracleResult(oracle=self.name, probability=1.0, confidence=0.9,
                                    polarity=OraclePolarity.SUPPORT, target=OracleTarget.HISTORICALITY,
                                    directness=directness, source_family=meta, note=note)
            return OracleResult(oracle=self.name, probability=1.0, confidence=0.9,
                                polarity=OraclePolarity.CONTRADICT, target=OracleTarget.CURRENTNESS,
                                directness=directness, source_family=meta, note="superseded_under_current_intent")
        if role is TemporalRole.CURRENT:
            if intent == "historical":
                return OracleResult(oracle=self.name, probability=0.3, confidence=0.6,
                                    polarity=OraclePolarity.NEUTRAL, target=OracleTarget.HISTORICALITY,
                                    directness=directness, source_family=meta, note="current_under_historical_intent")
            return OracleResult(oracle=self.name, probability=0.8, confidence=0.8,
                                polarity=OraclePolarity.SUPPORT, target=OracleTarget.CURRENTNESS,
                                directness=directness, source_family=meta, note="valid_at_as_of")
        return OracleResult(oracle=self.name, probability=0.0, confidence=0.4,
                            polarity=OraclePolarity.MISSING, target=OracleTarget.CURRENTNESS,
                            directness=0.5, source_family=meta, note="no_temporal_anchor")


class EvidenceOracle:
    """Diagnostic provenance strength — consumes the self_reinforcement vocabulary.

    A non-self anchor (git/test/user/log/...) is strong; anything without an external anchor
    (agent_inference, llm_summary, graphiti, unknown kinds) is weak. This oracle is
    intentionally excluded from the default oracle set: admission trust lives in the
    domain truth gate, and provenance strength is not query relevance. Missing evidence
    raises uncertainty (MISSING), never contradiction."""

    name = "evidence"
    source_family = "evidence"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        kinds = {kind.lower() for kind in metadata_strings(candidate.metadata.get("evidence_kinds"))}
        if not kinds:
            return OracleResult(oracle=self.name, probability=0.0, confidence=0.3,
                                polarity=OraclePolarity.MISSING, target=OracleTarget.RELEVANCE,
                                directness=0.3, source_family=self.source_family, note="no_evidence")
        strong = DEFAULT_EVIDENCE_KIND_REGISTRY.has_external_anchor(kinds)
        if strong:
            directness, confidence, probability = 1.0, 1.0, 1.0
        else:
            # No external anchor: only_self values, even for unknown/non-anchor kinds.
            directness, confidence, probability = 0.4, 0.5, 0.5
        return OracleResult(
            oracle=self.name, probability=probability, confidence=confidence,
            polarity=OraclePolarity.SUPPORT, target=OracleTarget.RELEVANCE,
            directness=directness, source_family=self.source_family,
            note=f"evidence={','.join(sorted(kinds))}",
        )


class IntentOracle:
    """Task-intent-aware relevance (a pure-relevance oracle, NOT a Warden).

    Reads the query's task intent (`query_intent.classify_intent`) and the candidate's
    content role (`artifact_role.derive_content_role`) and emits a RELEVANCE result whose
    probability is the intent->role affinity (`intent_affinity`). It NEVER contradicts: a
    wrong-role-for-task hit is less *helpful*, not *unsafe* — so it lifts the relevance band
    of task-appropriate artifacts and gives PENALIZE or IGNORE no ranking lift. That is why
    intent is an oracle and gets no paired warden (only invariant dimensions —
    scope/currentness/anchoring — do).

    It joins the combiner as one more capped source family ("intent"); no combiner change.
    Lifecycle status stays owned by the temporal producer — the classifier only selects the
    temporal lens (see `intent_affinity.task_intents_to_lens`, wired at the recall entry
    point), never recomputing supersession here.

    Graduated into `default_oracles()` after the archolith-bench gate passed under a real
    embedder (text-embedding-3-small) AND a local model AND the lexical stub — identically,
    because the controlled corpus carries role in metadata, so intent's contribution is
    embedder-invariant (bench `d3811a2`)."""

    name = "intent"
    source_family = "intent"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        hits, confidence = query.task_intents
        if confidence is IntentConfidence.LOW:
            # Unclassifiable -> stay neutral, never distort baseline (missing != falsity).
            return OracleResult(
                oracle=self.name, probability=0.25, confidence=0.5,
                polarity=OraclePolarity.NEUTRAL, target=OracleTarget.RELEVANCE,
                source_family=self.source_family, note="low-confidence intent -> neutral",
            )
        intents = [hit.intent for hit in hits]
        roles = derive_content_role(candidate.metadata)
        aff, win_intent, win_role = resolve_affinity(intents, roles)
        weight = affinity_to_weight(aff)
        polarity = OraclePolarity.SUPPORT if weight > 0 else OraclePolarity.NEUTRAL
        return OracleResult(
            oracle=self.name, probability=weight, confidence=1.0,
            polarity=polarity, target=OracleTarget.RELEVANCE,
            source_family=self.source_family,
            note=f"{win_intent.value}:{win_role.value}={aff.value} w={weight:.2f}",
        )


def _s(value: object) -> str | None:
    return str(value) if value not in (None, "") else None


def is_inline_oracle(oracle: RetrievalOracle) -> bool:
    """Only known bounded local implementations may run on the recall loop."""
    if type(oracle) is SemanticOracle:
        return type(oracle.scorer) is LexicalSemanticScorer
    return type(oracle) in (StructureOracle, ScopeOracle, TemporalOracle, IntentOracle, EvidenceOracle)


def default_oracles(semantic_scorer: SemanticScorer | None = None) -> list[RetrievalOracle]:
    """The cheap oracle set in deterministic priority order.

    Includes IntentOracle (graduated under a real embedder, bench `d3811a2`). It is a
    pure-RELEVANCE family, capped + independence-discounted by the combiner like any other,
    and returns NEUTRAL on low-confidence queries — so it never distorts a query that carries
    no task intent."""
    oracles: list[RetrievalOracle] = [
        SemanticOracle(semantic_scorer), StructureOracle(), ScopeOracle(),
        TemporalOracle(), IntentOracle(),
    ]
    return oracles
