"""Assertion pipeline — the Oracle -> Warden handoff (observe -> decide).

Ties the retrieval stack together end to end:

    OracleExecutor (R4)  observe  -> per-candidate OracleResults
    OracleCombiner (R7)  rank     -> ranked ids + per-candidate OraclePacket
    WardenChain          decide   -> admit / flag / attenuate / refuse each ranked candidate

The combiner RANKS; the wardens DECIDE whether each ranked candidate may enter the agent's
current-truth context. The result is bucketed like the belief recall packet:

    admitted   -> unqualified context (ADMIT or unlabeled ATTENUATE)
    flagged    -> shown but labeled, including attenuated rows with a qualifier
    score      -> combiner probability multiplied by any attenuation factor
    refused    -> kept out of current-truth context (superseded / wrong-scope / unsafe) — REFUSE

ScopeWarden reads the caller's candidate identity; OracleAdmissionWarden reads its
OraclePacket. The optional executor prefetch seam may enrich scoring metadata but
does not replace the caller's identity or other guard inputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from menhir.domain.belief import QueryIntent
from menhir.domain.intent_affinity import task_intents_to_lens
from menhir.domain.oracles import (
    CandidateMemory,
    OraclePacket,
    OraclePolarity,
    OracleTarget,
    QueryContext,
)
from menhir.domain.scope import MemoryScope
from menhir.domain.temporal import (
    RecallTemporalContext,
    TemporalRole,
    temporal_fact_metadata,
    temporal_role,
)
from menhir.domain.temporal_intent import capture_recall_temporal
from menhir.domain.truth.labels import WardenLabel, merge_labels
from menhir.domain.warden import (
    ContradictionWarden,
    OracleAdmissionWarden,
    ScopeWarden,
    Warden,
    WardenChain,
    WardenContext,
    WardenDecision,
    WardenVerdict,
    temporal_assertion_verdict,
)
from menhir.services.oracle_executor import OracleExecutor
from menhir.services.retrieval_oracles import default_oracles

# ANY keeps the current guard for unsafe and superseded rows; TemporalOracle emits historical
# support (rather than a currentness contradiction) for eligible past evidence. Only open
# conflicts differ under ANY: run() sets checks_currentness, so they are labelled, not refused.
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
    labels: tuple[WardenLabel, ...] = ()  # every label that applies; first is ``label``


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
        """All results in final order, including any reranking from attenuation."""
        return sorted([*self.admitted, *self.flagged, *self.refused], key=lambda r: r.rank)


def _marked_erased(candidate: CandidateMemory) -> bool:
    # Positive persisted tombstones suffice to refuse dispatch; missing metadata is
    # not proof that a native erasure-marker lookup was performed.
    return (
        candidate.metadata.get("erased_at") is not None
        or candidate.metadata.get("processing_substage") == "deleted_by_user"
    )


def _active_conflict_group(group_id: object) -> bool:
    # A blank ID is a cleared group; any other present ID, numeric included, still marks one.
    if isinstance(group_id, str):
        return bool(group_id.strip())
    return group_id is not None and group_id is not False


def _apply_temporal_verdict(ctx: WardenContext, verdict: WardenVerdict) -> WardenVerdict:
    """Add a fallback temporal qualifier without undoing a refusal or damping."""
    if verdict.decision is WardenDecision.REFUSE:
        return verdict
    temporal = temporal_assertion_verdict(ctx.temporal_role, ctx.intent)
    if temporal is None:
        return verdict
    if temporal.decision is WardenDecision.REFUSE:
        return replace(temporal, factor=verdict.factor)
    if verdict.label is not None:
        return replace(verdict, labels=merge_labels(verdict.labels, temporal.labels))
    if verdict.decision is WardenDecision.ATTENUATE:
        return replace(verdict, label=temporal.label)
    return replace(temporal, factor=verdict.factor)


def _label_replaced_history(
    ctx: WardenContext, temporal: RecallTemporalContext, verdict: WardenVerdict,
) -> WardenVerdict:
    """Label replaced memories on an undated question about the past, where the admission guard
    admits them as plain rows. Runs after the chain, so a conflict label is never replaced:
    a row that already has another label keeps it and gets historical added behind it.

    Rows past their own end date are left to recall, which labels them and clears their authority."""
    if (
        verdict.decision is WardenDecision.REFUSE
        or WardenLabel.HISTORICAL in verdict.labels
        or temporal.cutoff is not None
        or ctx.temporal_role is TemporalRole.EXPIRED_WORLD
        or not any(
            r.target is OracleTarget.HISTORICALITY and r.polarity is OraclePolarity.SUPPORT
            and not r.failed and r.confidence > 0
            for r in ctx.oracle_packet.results
        )
    ):
        return verdict
    if verdict.label is not None:
        return replace(
            verdict, labels=merge_labels(verdict.labels, (WardenLabel.HISTORICAL,)),
            reason=f"{verdict.reason}; replaced memory on a past question",
        )
    decision = WardenDecision.FLAG if verdict.decision is WardenDecision.ADMIT else verdict.decision
    return replace(
        verdict, decision=decision, label=WardenLabel.HISTORICAL,
        reason=f"{verdict.reason}; replaced memory on a past question",
    )


def _bucket_results(outcome: AssertionOutcome, results: list[AdmissionResult]) -> None:
    # Move only non-refused rows; keep existing refusal rank slots and stable ties.
    if any(
        r.decision is WardenDecision.ATTENUATE
        and r.score < round(outcome.packets[r.candidate_id].combined_probability, 6)
        for r in results
    ):
        eligible = iter(sorted(
            (r for r in results if r.decision is not WardenDecision.REFUSE),
            key=lambda r: -r.score,
        ))
        results = [
            row if row.decision is WardenDecision.REFUSE else replace(next(eligible), rank=row.rank)
            for row in results
        ]
    for row in results:
        if row.decision is WardenDecision.REFUSE:
            outcome.refused.append(row)
        elif row.decision is WardenDecision.FLAG or row.label is not None:
            outcome.flagged.append(row)
        else:
            outcome.admitted.append(row)


class AssertionPipeline:
    """Run observe (oracles) -> rank (combiner) -> decide (wardens) for a query."""

    def __init__(self, combiner, *, executor: OracleExecutor | None = None,
                 wardens: list[Warden] | None = None, auto_intent: bool = True,
                 contradiction_interrupt: bool = False) -> None:
        self.executor = OracleExecutor(default_oracles()) if executor is None else executor
        self.combiner = combiner
        # The handoff chain: scope (metadata) + oracle-axis (packet).
        default = [ScopeWarden(), OracleAdmissionWarden()]
        if contradiction_interrupt:
            default.append(ContradictionWarden())
        self.chain = WardenChain(wardens or default)
        self.wardens = self.chain.wardens
        self.auto_intent = auto_intent

    def _resolve_intent(self, query: QueryContext) -> QueryContext:
        """Derive the temporal lens from the query text when the caller did not pin one.

        Convention (plan Phase 2 #5): a default ``intent="current"`` means "use default
        behavior" -> classify the task intent and let it select the lens (avoid_repeat ->
        historical, verify_currentness -> any, else current). An explicitly non-default intent
        is honored as-is. The classifier only ever upgrades the default on an explicit history
        cue; a no-cue query classifies LOW and the lens stays "current" (no change).
        Explicit historical task cues also include recall-personal-history."""
        if not self.auto_intent or query.intent != "current":
            return query
        hits, _ = query.task_intents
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
        # Keep a single first-wins input snapshot for both dispatch and admission, and never
        # accept results for identities absent from the caller's candidates.
        by_id: dict[str, CandidateMemory] = {}
        for candidate in candidates:
            by_id.setdefault(candidate.id, candidate)
        erased = {c.id for c in candidates if _marked_erased(c)}
        dispatch = {cid: c for cid, c in by_id.items() if cid not in erased}
        evaluated = await self.executor.evaluate(query, list(dispatch.values())) if dispatch else {}
        grouped = {cid: evaluated[cid] for cid in dispatch if cid in evaluated}
        ranked_ids, packets = self.combiner.rank(query, grouped)
        intent = _INTENT.get(query.intent, QueryIntent.CURRENT)

        outcome = AssertionOutcome(
            oracle_failures=sum(1 for rs in grouped.values() if any(r.failed for r in rs)),
            packets=packets,
        )
        q_scope = MemoryScope(repo=query.repo, project=query.project, branch=query.branch, namespace=query.namespace)
        results = []
        for rank, cid in enumerate(ranked_ids):
            candidate = by_id[cid]
            packet = packets[cid]
            group_id = candidate.metadata.get("conflict_group_id")
            status = candidate.metadata.get("conflict_status")
            active_group = _active_conflict_group(group_id)
            ctx = WardenContext(
                candidate_id=cid, intent=intent,
                query_scope=q_scope, candidate_scope=MemoryScope.from_candidate_metadata(candidate.metadata),
                oracle_packet=packet,
                temporal_role=temporal_role(temporal_fact_metadata(candidate.metadata), context=query.temporal),
                recorded_conflict=active_group and status == "unresolved",
                pending_conflict=active_group and status == "pending_llm_review",
                # Both aging writers clear the group ID but keep this state for the #652 warning.
                unsettled_conflict=status == "auto-resolved",
                checks_currentness=query.intent == "any",
            )
            verdict = _apply_temporal_verdict(ctx, self.chain.evaluate(ctx))
            verdict = _label_replaced_history(ctx, query.temporal, verdict)
            results.append(AdmissionResult(
                candidate_id=cid, rank=rank,
                score=round(packet.combined_probability * verdict.factor, 6),
                decision=verdict.decision, label=verdict.label, reason=verdict.reason,
                labels=verdict.labels,
            ))
        # Preserve the refusal for consumers without constructing an oracle packet.
        results.extend(
            AdmissionResult(cid, rank, 0.0, WardenDecision.REFUSE, reason="erasure:refuse")
            for rank, cid in enumerate((cid for cid in by_id if cid not in dispatch), start=len(results))
        )
        _bucket_results(outcome, results)
        return outcome
