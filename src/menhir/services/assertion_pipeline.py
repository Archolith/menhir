"""Assertion pipeline — the Oracle -> Warden handoff (observe -> decide).

Ties the retrieval stack together end to end:

    OracleExecutor (R4)  observe  -> per-candidate OracleResults
    OracleCombiner (R7)  rank     -> ranked ids + per-candidate OraclePacket
    WardenChain          decide   -> admit / flag / attenuate / refuse each ranked candidate

The combiner RANKS; the wardens DECIDE whether each ranked candidate may enter the agent's
current-truth context. The result is bucketed like the belief recall packet:

    admitted   -> current-truth context, in ranked order (ADMIT), score = combiner probability
                  (x attenuation factor)
    flagged    -> shown but labeled (historical / conflict / uncertain) — FLAG
    refused    -> kept out of current-truth context (superseded / wrong-scope / unsafe) — REFUSE

Wardens read one shared snapshot: ScopeWarden reads the candidate
metadata (scope), OracleAdmissionWarden reads the OraclePacket (currentness/
conflict). No double-application — each warden owns a disjoint axis.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from menhir.domain.belief import QueryIntent
from menhir.domain.intent_affinity import task_intents_to_lens
from menhir.domain.oracles import CandidateMemory, OraclePacket, QueryContext
from menhir.domain.query_intent import classify_intent
from menhir.domain.scope import MemoryScope
from menhir.domain.temporal import RecallTemporalContext, temporal_fact_metadata, temporal_role
from menhir.domain.temporal_intent import capture_recall_temporal
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.warden import (
    ContradictionWarden,
    OracleAdmissionWarden,
    ScopeWarden,
    Warden,
    WardenChain,
    WardenContext,
    WardenDecision,
    temporal_assertion_verdict,
)
from menhir.services.oracle_executor import OracleExecutor
from menhir.services.retrieval_oracles import default_oracles

# Map the oracle QueryContext intent string to the warden QueryIntent enum.
_INTENT = {"current": QueryIntent.CURRENT, "historical": QueryIntent.HISTORICAL, "any": QueryIntent.CURRENT}


@dataclass(frozen=True)
class AdmissionResult:
    """One ranked candidate's final admission decision."""

    candidate_id: str
    rank: int
    score: float                 # combiner probability x any warden attenuation
    decision: WardenDecision
    label: WardenLabel | None = None  # warden FLAG qualifier — always a WardenLabel value
    reason: str = ""


@dataclass
class AssertionOutcome:
    """The bucketed pipeline result (mirrors the belief recall packet)."""

    admitted: list[AdmissionResult] = field(default_factory=list)   # current-truth context
    flagged: list[AdmissionResult] = field(default_factory=list)    # shown, labeled
    refused: list[AdmissionResult] = field(default_factory=list)    # kept out
    oracle_failures: int = 0  # candidates with at least one failed oracle result
    # The combiner's per-candidate packets, for explain output.
    packets: dict[str, OraclePacket] = field(default_factory=dict)

    @property
    def ranked(self) -> list[AdmissionResult]:
        """All results in the combiner's rank order (admitted+flagged+refused interleaved)."""
        return sorted([*self.admitted, *self.flagged, *self.refused], key=lambda r: r.rank)


def _candidate_scope(candidate: CandidateMemory) -> MemoryScope:
    m = candidate.metadata
    def s(k): return str(m[k]) if m.get(k) not in (None, "") else None
    return MemoryScope(repo=s("repo"), project=s("project"), branch=s("branch"), namespace=s("namespace"))


class AssertionPipeline:
    """Run observe (oracles) -> rank (combiner) -> decide (wardens) for a query."""

    def __init__(self, combiner, *, executor: OracleExecutor | None = None,
                 wardens: list[Warden] | None = None, auto_intent: bool = True,
                 contradiction_interrupt: bool = False) -> None:
        self.executor = executor or OracleExecutor(default_oracles())
        self.combiner = combiner
        # The handoff chain: scope (metadata) + oracle-axis (packet).
        default = [ScopeWarden(), OracleAdmissionWarden()]
        if contradiction_interrupt:
            default.append(ContradictionWarden())
        self.wardens = wardens or default
        self.chain = WardenChain(self.wardens)
        self.auto_intent = auto_intent

    def _resolve_intent(self, query: QueryContext) -> QueryContext:
        """Derive the temporal lens from the query text when the caller did not pin one.

        Convention (plan Phase 2 #5): a default ``intent="current"`` means "use default
        behavior" -> classify the task intent and let it select the lens (avoid_repeat ->
        historical, verify_currentness -> any, else current). An explicitly non-default intent
        is honored as-is. The classifier only ever upgrades the default on an explicit history
        cue; a no-cue query classifies LOW and the lens stays "current" (no change)."""
        if not self.auto_intent or query.intent != "current":
            return query
        hits, _ = classify_intent(query.text)
        lens = task_intents_to_lens([h.intent for h in hits])
        return query if lens == "current" else replace(query, intent=lens)

    async def run(self, query: QueryContext, candidates: list[CandidateMemory]) -> AssertionOutcome:
        query = self._resolve_intent(query)
        if query.temporal is None:
            temporal = (
                RecallTemporalContext.capture(
                    query.as_of_time, world_only=query.as_of_world_only, knowledge_only=not query.as_of_world_only,
                )
                if query.as_of_time is not None else capture_recall_temporal(query.text)
            )
            query = replace(query, temporal=temporal)
        grouped = await self.executor.evaluate(query, candidates)
        # The executor keys by candidate id; the combiner breaks score ties by incoming order.
        # Re-key in the caller's order so ties (and an all-neutral oracle outage) keep the
        # caller's ranking instead of id order.
        caller_order = {c.id: grouped[c.id] for c in candidates if c.id in grouped}
        grouped = caller_order | {cid: r for cid, r in grouped.items() if cid not in caller_order}
        ranked_ids, packets = self.combiner.rank(query, grouped)
        by_id = {c.id: c for c in candidates}
        intent = _INTENT.get(query.intent, QueryIntent.CURRENT)

        outcome = AssertionOutcome(
            oracle_failures=sum(1 for rs in grouped.values() if any(r.failed for r in rs)),
            packets=packets,
        )
        q_scope = MemoryScope(repo=query.repo, project=query.project, branch=query.branch, namespace=query.namespace)
        for rank, cid in enumerate(ranked_ids):
            candidate = by_id[cid]
            packet = packets[cid]
            ctx = WardenContext(
                candidate_id=cid, intent=intent,
                query_scope=q_scope, candidate_scope=_candidate_scope(candidate),
                oracle_packet=packet,
                temporal_role=temporal_role(temporal_fact_metadata(candidate.metadata), context=query.temporal),
                recorded_conflict=(bool(candidate.metadata.get("conflict_group_id"))
                                   and candidate.metadata.get("conflict_status") == "unresolved"),
                pending_conflict=(bool(candidate.metadata.get("conflict_group_id"))
                                  and candidate.metadata.get("conflict_status") == "pending_llm_review"),
                unsettled_conflict=candidate.metadata.get("conflict_status") == "auto-resolved",
            )
            verdict = self.chain.evaluate(ctx)
            temporal_verdict = temporal_assertion_verdict(ctx.temporal_role, intent)
            if temporal_verdict is not None and verdict.decision is not WardenDecision.REFUSE:
                if temporal_verdict.decision is WardenDecision.REFUSE or verdict.label is None:
                    verdict = replace(temporal_verdict, factor=verdict.factor)
            result = AdmissionResult(
                candidate_id=cid, rank=rank,
                score=round(packet.combined_probability * verdict.factor, 6),
                decision=verdict.decision, label=verdict.label, reason=verdict.reason,
            )
            if verdict.decision is WardenDecision.REFUSE:
                outcome.refused.append(result)
            elif verdict.decision is WardenDecision.FLAG:
                outcome.flagged.append(result)
            else:  # ADMIT or ATTENUATE both enter current-truth context (attenuated score)
                outcome.admitted.append(result)
        return outcome
