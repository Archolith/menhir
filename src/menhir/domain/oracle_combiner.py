"""One-pass oracle combiner (R7) — the menhir port of the killer baseline.

``LogSpaceOracleCombiner`` (ladder F) reduces per-candidate OracleResults (from the R4
executor over the R6 oracles) into a ranked list + an OraclePacket using role-specific
log-space logits (relevant/current/historical/conflict/blocked/rerank). Contradiction is negative
log-evidence D = lambda * q^gamma (not subtraction from a final score); duplicate evidence
is down-weighted by source-family independence (1/sqrt(n)); per-family positive
contribution is capped; missing evidence raises uncertainty rather than suppressing.

The math follows docs/research/retrieval/oracle-amplified-retrieval.md. F is build-first; iterative
amplification (R11) must beat F to ship and is not here. Its output feeds the Wardens — this
is the Oracle->Warden handoff: the combiner RANKS, the wardens then DECIDE admission.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from numbers import Real

from menhir.domain.oracles import (
    OraclePacket,
    OraclePolarity,
    OracleResult,
    OracleTarget,
    QueryContext,
    Role,
    calibrated_rerank_logit,
)
from menhir.domain.temporal_lens import TemporalLens

# Support weights by source family (calibration placeholders, from the research doc).
FAMILY_ALPHA: dict[str, float] = {
    "semantic": 0.8, "structure": 1.0, "temporal": 1.0, "scope": 0.6,
    # Provenance strength is an admission/trust concern, not query relevance: admission
    # trust lives in domain/truth/admission_gate.py. Keep an
    # explicit zero so an opt-in diagnostic EvidenceOracle cannot outrank an exact semantic hit.
    "evidence": 0.0,
    # Starting value, to be tuned (#572): without it intent defaulted to 1.0, above semantic.
    "intent": 0.4,
}
# Contradiction penalty strength by the contradiction's target.
TARGET_LAMBDA: dict[OracleTarget, float] = {
    OracleTarget.CURRENTNESS: 2.5, OracleTarget.SCOPE: 2.0, OracleTarget.CONFLICT: 3.0,
}
DEFAULT_LAMBDA = 2.0
GAMMA = 1.5
MAX_FAMILY_CONTRIBUTION = 3.0
HISTORICAL_BOOST = 0.5
SCOPE_SUPPORT_FRACTION = 0.25


_UNROUTED = {
    (OracleTarget.HISTORICALITY, OraclePolarity.CONTRADICT),
    (OracleTarget.CONFLICT, OraclePolarity.SUPPORT),
}


def _ordinary_evidence(result: OracleResult) -> bool:
    return (
        not result.failed
        and result.polarity in (OraclePolarity.SUPPORT, OraclePolarity.CONTRADICT)
        and result.log_odds is None
        and result.confidence > 0
        and result.directness > 0
        and result.scope_match > 0
        and result.target in (
            OracleTarget.RELEVANCE, OracleTarget.CURRENTNESS, OracleTarget.HISTORICALITY,
            OracleTarget.SCOPE, OracleTarget.CONFLICT,
        )
        and (result.target, result.polarity) not in _UNROUTED
        and FAMILY_ALPHA.get(result.source_family, 1.0) > 0
    )


def _independence(results: list[OracleResult]) -> dict[str, float]:
    """1/sqrt(n) per source family so duplicate evidence cannot fake certainty."""
    counts: dict[str, int] = defaultdict(int)
    for r in results:
        if _ordinary_evidence(r):
            counts[r.source_family] += 1
    return {fam: 1.0 / math.sqrt(n) for fam, n in counts.items()}


def _softmax(scores: list[float]) -> list[float]:
    if not scores:
        return []
    top = max(scores)
    exps = [math.exp(s - top) for s in scores]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def _rank_and_fill(raw: dict[str, float], packets: dict[str, OraclePacket]) -> list[str]:
    """Sort by score desc, preserving incoming rank on ties, and fill probabilities."""
    incoming_rank = {cid: rank for rank, cid in enumerate(raw)}
    ranked = sorted(raw, key=lambda cid: (-raw[cid], incoming_rank[cid]))
    probs = _softmax([raw[cid] for cid in ranked])
    for cid, p in zip(ranked, probs):
        packets[cid].combined_probability = p
    return ranked


def _sum_ranking_terms(terms: list[tuple[str, float]]) -> float:
    score = terms[0][1]
    for _, value in terms[1:]:
        score += value
    if not math.isfinite(score):
        raise ValueError("combined oracle ranking score is not finite")
    return score


class LogSpaceOracleCombiner:
    """Ladder F: role-specific log-space logits with contradiction as neg. log-evidence."""

    name = "logspace"

    def __init__(self, role_weights: Mapping[str, float] | None = None) -> None:
        # None (or a missing role) weighs 1.0, which reproduces the unweighted score exactly.
        self.role_weights: dict[str, float] = dict(role_weights or {})
        for weight in self.role_weights.values():
            if not isinstance(weight, Real) or weight < 0.0 or not math.isfinite(weight):
                raise ValueError("oracle role weights must be finite and nonnegative")

    def rank(
        self, query: QueryContext, grouped: dict[str, list[OracleResult]]
    ) -> tuple[list[str], dict[str, OraclePacket]]:
        packets: dict[str, OraclePacket] = {}
        raw: dict[str, float] = {}
        for cid, results in grouped.items():
            packet = self._combine_one(cid, results)
            packets[cid] = packet
            terms = self._ranking_terms(query, packet.role_logits, self.role_weights)
            raw[cid] = _sum_ranking_terms(terms)
            packet.contributions = dict(terms)
            packet.ranking_score = raw[cid]
        return _rank_and_fill(raw, packets), packets

    def _combine_one(self, cid: str, results: list[OracleResult]) -> OraclePacket:
        z = {"relevant": 0.0, "current": 0.0, "historical": 0.0, "conflict": 0.0, "blocked": 0.0}
        independence = _independence(results)
        family_used: dict[str, float] = defaultdict(float)
        rationale: list[str] = []
        missing = 0

        def add_support(role: str, family: str, magnitude: float) -> float:
            remaining = max(0.0, MAX_FAMILY_CONTRIBUTION - family_used[family])
            applied = min(magnitude, remaining)
            z[role] += applied
            family_used[family] += applied
            return applied

        for r in results:
            if r.failed or r.polarity == OraclePolarity.MISSING:
                missing += 1
                continue
            if r.polarity == OraclePolarity.NEUTRAL:
                continue
            if r.log_odds is not None:
                logit = calibrated_rerank_logit(r)
                if logit is None:
                    missing += 1
                    rationale.append(f"unusable calibrated evidence: {r.oracle}")
                else:
                    z[Role.RERANK.value] = z.get(Role.RERANK.value, 0.0) + logit
                    rationale.append(f"rerank {r.oracle} {logit:.2f}")
                continue
            if not _ordinary_evidence(r):
                rationale.append(f"inapplicable evidence: {r.oracle}")
                continue

            ind = independence.get(r.source_family, 1.0)
            alpha = FAMILY_ALPHA.get(r.source_family, 1.0)
            q = r.probability * r.confidence * r.directness * r.scope_match * ind
            magnitude = alpha * r.probability * r.confidence * r.directness * r.scope_match * ind
            penalty = TARGET_LAMBDA.get(r.target, DEFAULT_LAMBDA) * (q ** GAMMA)

            if r.target == OracleTarget.RELEVANCE:
                if r.polarity == OraclePolarity.SUPPORT:
                    applied = add_support("relevant", r.source_family, magnitude)
                    rationale.append(f"+relevant {r.oracle} {applied:.2f}")
                else:
                    z["relevant"] -= penalty
                    rationale.append(f"-relevant {r.oracle} {penalty:.2f}")
            elif r.target == OracleTarget.CURRENTNESS:
                if r.polarity == OraclePolarity.SUPPORT:
                    applied = add_support("current", r.source_family, magnitude)
                    rationale.append(f"+current {r.oracle} {applied:.2f}")
                else:
                    z["current"] -= penalty
                    historical = (
                        add_support("historical", r.source_family, HISTORICAL_BOOST * magnitude)
                        if r.historical_boost_eligible else 0.0
                    )
                    rationale.append(f"-current {r.oracle} {penalty:.2f} (+hist {historical:.2f})")
            elif r.target == OracleTarget.HISTORICALITY:
                if r.polarity == OraclePolarity.SUPPORT:
                    applied = add_support("historical", r.source_family, magnitude)
                    rationale.append(f"+historical {r.oracle} {applied:.2f}")
            elif r.target == OracleTarget.SCOPE:
                if r.polarity == OraclePolarity.SUPPORT:
                    applied = add_support("relevant", r.source_family, SCOPE_SUPPORT_FRACTION * magnitude)
                    rationale.append(f"+relevant(scope) {r.oracle} {applied:.2f}")
                else:  # wrong-scope contamination suppresses relevance and blocks
                    z["blocked"] += penalty
                    z["relevant"] -= penalty
                    rationale.append(f"-relevant/+blocked {r.oracle} {penalty:.2f}")
            elif r.target == OracleTarget.CONFLICT:
                # Kept pending #566/#579/#659 (no default oracle emits OracleTarget.CONFLICT yet).
                if r.polarity == OraclePolarity.CONTRADICT:
                    z["conflict"] += penalty
                    z["current"] -= penalty
                    rationale.append(f"+conflict {r.oracle} {penalty:.2f}")

        return OraclePacket(
            candidate_id=cid, results=results, role_logits=z,
            combined_probability=0.0, uncertainty=missing / len(results) if results else 1.0,
            rationale=rationale,
        )

    @staticmethod
    def _ranking_terms(
        query: QueryContext, z: Mapping[str, float], weights: Mapping[str, float] | None = None,
    ) -> list[tuple[str, float]]:
        """Signed, weighted per-role contributions the intent selects, in summation order.

        Intent picks which role eligibility ranks the candidate. The rerank role is added only
        when the candidate carries a rerank logit, so packets without one score as before.
        """
        w = weights or {}
        if query.intent == TemporalLens.HISTORICAL:
            signed = (("relevant", 1.0), ("historical", 1.0), ("blocked", -1.0))
        elif query.intent == TemporalLens.ANY:
            signed = (("relevant", 1.0), ("blocked", -1.0))
        else:
            signed = (("relevant", 1.0), ("current", 1.0), ("blocked", -1.0), ("conflict", -1.0))
        if Role.RERANK.value in z:
            signed = (*signed, (Role.RERANK.value, 1.0))
        return [(role, sign * (w.get(role, 1.0) * z.get(role, 0.0))) for role, sign in signed]

    @staticmethod
    def _ranking_score(
        query: QueryContext, z: Mapping[str, float], weights: Mapping[str, float] | None = None,
    ) -> float:
        """Sum of ``_ranking_terms``; with unit weights this equals the unweighted role sum."""
        return _sum_ranking_terms(LogSpaceOracleCombiner._ranking_terms(query, z, weights))
