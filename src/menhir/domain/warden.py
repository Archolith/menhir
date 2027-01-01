"""Wardens — the assertion-boundary guard layer (peer of Oracle and Mutator).

The three object types in menhir's recall/knowledge stack:

    Oracle   observe -> a score/signal over a candidate (read-only)
    Warden   guard   -> an operational decision on whether a retrieved memory may enter
                        the agent's current-truth context (admit / flag / attenuate / refuse)
    Mutator  write   -> the persistence boundary

A Warden consumes a candidate + context (query intent, session retrieval stats — the
signals produced by Oracles) and returns a WardenVerdict. It does NOT score (Oracle) and
does NOT write (Mutator). The concrete wardens wrap the policies already built as pure
functions:

    ExhaustionWarden       <- exhaustion.exhaustion_decision
    ScopeWarden            <- candidate identity scope
    OracleAdmissionWarden  <- temporal and oracle evidence
    ContradictionWarden    <- recorded and oracle conflict evidence

Multiple wardens compose through WardenChain (most-restrictive-wins), the way Oracles
compose through a combiner.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from numbers import Real
from enum import Enum
from typing import Protocol, runtime_checkable

from menhir.domain.belief import QueryIntent
from menhir.domain.exhaustion import (
    DEFAULT_EXHAUSTION_ATTENUATION,
    ExhaustionDecision,
    RetrievalStats,
    exhaustion_decision,
)
from menhir.domain.oracles import OraclePacket, OraclePolarity, OracleResult, OracleTarget
from menhir.domain.scope import MemoryScope, scope_conflict
from menhir.domain.temporal import TemporalRole
from menhir.domain.truth.labels import WardenLabel, merge_labels


class WardenDecision(str, Enum):
    """An operational decision at the assertion boundary, in increasing restrictiveness."""

    ADMIT = "admit"          # allow into current-truth context unchanged
    FLAG = "flag"            # admit, but labeled (historical / conflict / uncertain)
    ATTENUATE = "attenuate"  # admit with a damped score
    REFUSE = "refuse"        # keep out of current-truth context (suppressed / unsafe)


# Restrictiveness order for combining verdicts (later = more restrictive wins).
_RESTRICTIVENESS = {
    WardenDecision.ADMIT: 0,
    WardenDecision.FLAG: 1,
    WardenDecision.ATTENUATE: 2,
    WardenDecision.REFUSE: 3,
}


@dataclass(frozen=True)
class WardenVerdict:
    """A warden's decision on a candidate, with provenance."""

    decision: WardenDecision
    warden: str
    reason: str = ""
    label: WardenLabel | None = None  # set for FLAG — always a WardenLabel value
    factor: float = 1.0               # score multiplier for ATTENUATE (1.0 otherwise)
    labels: tuple[WardenLabel, ...] = ()  # every label that applies; first is ``label``

    def __post_init__(self) -> None:
        # Keep ``label`` first; a replaced ``label`` goes in front of the earlier ones.
        object.__setattr__(self, "labels", merge_labels((self.label,), self.labels))


@dataclass(frozen=True)
class WardenContext:
    """Everything a warden might read about one candidate. Each warden uses what it needs."""

    candidate_id: str
    intent: QueryIntent = QueryIntent.CURRENT
    retrieval_stats: RetrievalStats | None = None
    query_scope: MemoryScope | None = None      # where the query is asked
    candidate_scope: MemoryScope | None = None  # where the candidate memory lives
    oracle_packet: OraclePacket | None = None
    temporal_role: TemporalRole = TemporalRole.UNKNOWN   # the R7 combiner output for this candidate
    recorded_conflict: bool = False  # persisted conflict group with unresolved status
    pending_conflict: bool = False   # conflict group still pending_llm_review (#651)
    unsettled_conflict: bool = False  # conflict auto-resolved without a decision (#652)
    checks_currentness: bool = False  # "is this still true?": open conflicts are labelled, not refused


@runtime_checkable
class Warden(Protocol):
    name: str

    def evaluate(self, ctx: WardenContext) -> WardenVerdict: ...


@dataclass
class ExhaustionWarden:
    """Guards against unproductive retrieval loops (session-local exhaustion)."""

    name: str = "exhaustion"
    attenuation: float = DEFAULT_EXHAUSTION_ATTENUATION

    def evaluate(self, ctx: WardenContext) -> WardenVerdict:
        stats = ctx.retrieval_stats
        if stats is None:
            return WardenVerdict(WardenDecision.ADMIT, self.name, reason="no retrieval stats")
        decision = exhaustion_decision(stats)
        if decision is ExhaustionDecision.SUPPRESS:
            return WardenVerdict(WardenDecision.REFUSE, self.name, reason="retrieval loop")
        if decision is ExhaustionDecision.ATTENUATE:
            return WardenVerdict(WardenDecision.ATTENUATE, self.name, reason="repeating unproductively", factor=self.attenuation)
        return WardenVerdict(WardenDecision.ADMIT, self.name, reason="productive/within limit")


@dataclass
class ScopeWarden:
    """Guards against wrong-scope memory entering current context (SelfToleranceGate).

    Refuses a candidate whose repo/project/branch/namespace conflicts with the query's —
    an old-branch memory, another repo's memory, the same filename in a different project.
    Missing repo/project/branch is not a conflict, but an explicit query namespace
    requires verified candidate ownership. This is separate from temporal currentness."""

    name: str = "scope"

    def evaluate(self, ctx: WardenContext) -> WardenVerdict:
        if ctx.query_scope is None or (
            ctx.candidate_scope is None and ctx.query_scope.namespace is None
        ):
            return WardenVerdict(WardenDecision.ADMIT, self.name, reason="scope unknown")
        conflict, dims = scope_conflict(ctx.query_scope, ctx.candidate_scope or MemoryScope())
        if conflict:
            return WardenVerdict(WardenDecision.REFUSE, self.name, reason=f"wrong scope: {', '.join(dims)}")
        return WardenVerdict(WardenDecision.ADMIT, self.name, reason="same scope")


def temporal_assertion_verdict(role: TemporalRole, intent: QueryIntent) -> WardenVerdict | None:
    if role in (TemporalRole.NOT_YET_KNOWN, TemporalRole.NOT_YET_VALID, TemporalRole.INVALID_BOUNDS):
        return WardenVerdict(WardenDecision.REFUSE, "temporal", reason=role.value)
    if role is TemporalRole.FUTURE:
        return WardenVerdict(WardenDecision.FLAG, "temporal", reason="valid at future cutoff",
                             label=WardenLabel.FUTURE)
    if role is TemporalRole.EXPIRED_WORLD and intent is QueryIntent.CURRENT:
        return WardenVerdict(WardenDecision.FLAG, "temporal", reason=role.value,
                             label=WardenLabel.HISTORICAL)
    return None


def _affirmative_evidence(result: OracleResult) -> bool:
    """Failed or zero-confidence results are not affirmative admission evidence."""
    return not result.failed and result.confidence > 0


def _has_evidence(packet, target: OracleTarget, polarity: OraclePolarity) -> bool:
    return any(_affirmative_evidence(r) and r.target is target and r.polarity is polarity for r in packet.results)


def _blocked_reason(packet) -> str | None:
    blocked = packet.role_logits.get("blocked", 0.0)
    if not _valid_blocked_logit(blocked):
        return "invalid blocked logit"
    return "blocked logit > 0" if blocked > 0.0 else None


def _valid_blocked_logit(value: object) -> bool:
    try:
        return isinstance(value, Real) and math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


@dataclass
class OracleAdmissionWarden:
    """Decides admission from the R7 OraclePacket's currentness/historicality/conflict axis.

    This is the Oracle->Warden handoff: the oracle pipeline RANKS (the packet), this warden
    DECIDES whether the ranked candidate may enter current-truth context. It reads the
    per-result targets/polarities (the same temporal/conflict signals, now in oracle form) —
    NOT scope (ScopeWarden owns that), so the chain composes without double-applying.

      currentness CONTRADICT + current intent  -> REFUSE (superseded; don't assert as current)
      currentness CONTRADICT + historical intent -> ADMIT (that's what they asked for)
      historicality SUPPORT  + current intent  -> FLAG 'historical' (former belief)
      conflict CONTRADICT                       -> FLAG 'conflict'
      role_logits['blocked'] > 0                -> REFUSE (unsafe/contaminated)
      else                                      -> ADMIT
    """

    name: str = "oracle_admission"

    def evaluate(self, ctx: WardenContext) -> WardenVerdict:
        temporal = temporal_assertion_verdict(ctx.temporal_role, ctx.intent)
        if temporal is not None and temporal.decision is WardenDecision.REFUSE:
            return temporal
        packet = ctx.oracle_packet
        if packet is None:
            return temporal if temporal is not None else WardenVerdict(
                WardenDecision.ADMIT, self.name, reason="no oracle packet")
        current = ctx.intent is QueryIntent.CURRENT

        blocked_reason = _blocked_reason(packet)
        if blocked_reason is not None:
            return WardenVerdict(WardenDecision.REFUSE, self.name, reason=blocked_reason)

        currentness_contradicted = _has_evidence(packet, OracleTarget.CURRENTNESS, OraclePolarity.CONTRADICT)
        # Kept pending #566/#579 (bitemporal/supersession inputs) and #659.
        if currentness_contradicted and current:
            if temporal is not None and temporal.label is WardenLabel.HISTORICAL:
                # World-ended (belief still held): flagged historical, not refused as superseded.
                return temporal
            return WardenVerdict(WardenDecision.REFUSE, self.name, reason="superseded under current intent")

        conflict = _has_evidence(packet, OracleTarget.CONFLICT, OraclePolarity.CONTRADICT)
        # Kept pending #566/#579/#659 (no default oracle emits OracleTarget.CONFLICT yet).
        if conflict:
            return WardenVerdict(WardenDecision.FLAG, self.name, reason="oracle conflict", label=WardenLabel.CONFLICT)

        historical_support = _has_evidence(packet, OracleTarget.HISTORICALITY, OraclePolarity.SUPPORT)
        if historical_support and current:
            return WardenVerdict(WardenDecision.FLAG, self.name, reason="historical under current intent", label=WardenLabel.HISTORICAL)

        if temporal is not None:
            return temporal
        return WardenVerdict(WardenDecision.ADMIT, self.name, reason="oracle-clean")


@dataclass
class ContradictionWarden:
    """Guard 7 (ContradictionInterrupt): a contradiction interrupts CURRENT assertion.

    Contradiction (recorded unresolved conflict or oracle CONFLICT/CONTRADICT) means the
    candidate must not enter current-truth context until resolved -> REFUSE under current
    intent; historical intent still gets it, labeled 'conflict' (history is preserved), and so
    does a question that checks whether something is still true (S3.4.3 F11). This
    is stricter than OracleAdmissionWarden's FLAG; most-restrictive-wins makes the REFUSE win
    when both fire. Assertion-side only -- the Guard-1 heat-freeze is deferred (mutator side).
    """

    name: str = "contradiction"

    def _contradicted(self, ctx: WardenContext) -> bool:
        """Check recorded conflict and oracle results."""
        if ctx.recorded_conflict:
            return True
        packet = ctx.oracle_packet
        if packet is not None:
            return any(
                _affirmative_evidence(r)
                and r.target is OracleTarget.CONFLICT and r.polarity is OraclePolarity.CONTRADICT
                for r in packet.results
            )
        return False

    def evaluate(self, ctx: WardenContext) -> WardenVerdict:
        if not self._contradicted(ctx):
            # Pending / auto-resolved members are flagged under every intent, never refused.
            if ctx.pending_conflict:
                return WardenVerdict(
                    WardenDecision.FLAG, self.name,
                    reason="possible conflict, not yet reviewed",
                    label=WardenLabel.POSSIBLE_CONFLICT,
                )
            if ctx.unsettled_conflict:
                return WardenVerdict(
                    WardenDecision.FLAG, self.name,
                    reason="contradiction confirmed earlier, auto-resolved without a decision",
                    label=WardenLabel.UNSETTLED_CONFLICT,
                )
            return WardenVerdict(WardenDecision.ADMIT, self.name, reason="no contradiction")
        if ctx.intent is QueryIntent.CURRENT and not ctx.checks_currentness:
            return WardenVerdict(
                WardenDecision.REFUSE,
                self.name,
                reason="contradiction interrupts current assertion",
            )
        return WardenVerdict(
            WardenDecision.FLAG,
            self.name,
            reason=(
                "contradiction on a currentness check" if ctx.checks_currentness
                else f"contradiction under {ctx.intent.value} intent"
            ),
            label=WardenLabel.CONFLICT,
        )


@dataclass
class WardenChain:
    """Run several wardens over a candidate; the most restrictive verdict wins.

    Mirrors the oracle combiner but for decisions, not scores: REFUSE beats ATTENUATE
    beats FLAG beats ADMIT. ATTENUATE factors multiply across wardens without erasing
    the first qualifier in a tied decision class. The summary contains warden names and
    decisions, not extension-supplied reason text."""

    wardens: list[Warden] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.wardens = list(self.wardens)

    def evaluate(self, ctx: WardenContext) -> WardenVerdict:
        verdicts = [w.evaluate(ctx) for w in self.wardens]
        if not verdicts:
            return WardenVerdict(WardenDecision.ADMIT, "chain", reason="no wardens")
        winner = max(verdicts, key=lambda v: _RESTRICTIVENESS[v.decision])
        factor = 1.0
        for v in verdicts:
            factor *= v.factor
        reason = "; ".join(f"{v.warden}:{v.decision.value}" for v in verdicts)
        label = winner.label
        if winner.decision is WardenDecision.ATTENUATE and label is None:
            label = next((v.label for v in verdicts if v.decision is WardenDecision.FLAG and v.label is not None), None)
        labels: tuple[WardenLabel, ...] = ()
        if winner.decision in (WardenDecision.FLAG, WardenDecision.ATTENUATE):
            labels = merge_labels(
                (label,), *(v.labels for v in verdicts if v.decision is WardenDecision.FLAG),
            )
        return WardenVerdict(
            decision=winner.decision, warden="chain", reason=reason,
            label=label, factor=round(factor, 6), labels=labels,
        )
