"""Tests for the Warden layer (assertion-boundary guards; peer of Oracle/Mutator)."""

from __future__ import annotations

from menhir.domain.belief import QueryIntent
from menhir.domain.exhaustion import RetrievalStats, exhaustion_factor
from menhir.domain.scope import MemoryScope
from menhir.domain.oracles import OraclePacket, OraclePolarity, OracleResult, OracleTarget
from menhir.domain.warden import (
    ContradictionWarden,
    ExhaustionWarden,
    ScopeWarden,
    WardenChain,
    WardenContext,
    WardenDecision,
)


# --- ExhaustionWarden -------------------------------------------------------

def test_exhaustion_admit_attenuate_refuse() -> None:
    w = ExhaustionWarden()
    assert w.evaluate(WardenContext("c", retrieval_stats=RetrievalStats(retrievals_since_progress=1))).decision is WardenDecision.ADMIT
    damped = RetrievalStats(retrievals_since_progress=2)
    att = w.evaluate(WardenContext("c", retrieval_stats=damped))
    assert att.decision is WardenDecision.ATTENUATE
    assert att.factor == exhaustion_factor(damped) == 0.4
    assert w.evaluate(WardenContext("c", retrieval_stats=RetrievalStats(retrievals_since_progress=4))).decision is WardenDecision.REFUSE


# --- WardenChain (most restrictive wins) ------------------------------------

def test_chain_takes_most_restrictive() -> None:
    ctx = WardenContext(
        "c",
        retrieval_stats=RetrievalStats(retrievals_since_progress=4),  # exhaustion -> REFUSE
    )
    v = WardenChain([ScopeWarden(), ExhaustionWarden()]).evaluate(ctx)
    assert v.decision is WardenDecision.REFUSE
    assert "scope:admit" in v.reason and "exhaustion:refuse" in v.reason


def test_chain_multiplies_attenuation() -> None:
    ctx = WardenContext(
        "c",
        retrieval_stats=RetrievalStats(retrievals_since_progress=2),  # ATTENUATE 0.4
    )
    v = WardenChain([ScopeWarden(), ExhaustionWarden(attenuation=0.5)]).evaluate(ctx)
    assert v.decision is WardenDecision.ATTENUATE
    assert v.factor == 0.5


def test_empty_chain_admits() -> None:
    assert WardenChain([]).evaluate(WardenContext("c")).decision is WardenDecision.ADMIT


# --- ScopeWarden ------------------------------------------------------------

def test_scope_refuses_wrong_repo() -> None:
    ctx = WardenContext(
        "c", query_scope=MemoryScope(repo="menhir"), candidate_scope=MemoryScope(repo="yawn.dashboard"),
    )
    v = ScopeWarden().evaluate(ctx)
    assert v.decision is WardenDecision.REFUSE and "repo" in v.reason


def test_scope_admits_same_and_unknown() -> None:
    same = WardenContext("c", query_scope=MemoryScope(repo="menhir"), candidate_scope=MemoryScope(repo="menhir"))
    assert ScopeWarden().evaluate(same).decision is WardenDecision.ADMIT
    unknown = WardenContext("c")  # no scope on either side
    assert ScopeWarden().evaluate(unknown).decision is WardenDecision.ADMIT


def test_scope_warden_refuses_wrong_repo_inside_a_chain() -> None:
    """A candidate in the WRONG repo is REFUSEd by scope even when another warden admits it."""
    ctx = WardenContext(
        "c",
        query_scope=MemoryScope(repo="menhir"),
        candidate_scope=MemoryScope(repo="yawn.dashboard"),  # scope -> REFUSE
    )
    assert ExhaustionWarden().evaluate(ctx).decision is WardenDecision.ADMIT
    chain = WardenChain([ExhaustionWarden(), ScopeWarden()]).evaluate(ctx)
    assert chain.decision is WardenDecision.REFUSE


# --- ContradictionWarden (Guard 7) -----------------------------------------------


def _packet_with_conflict() -> OraclePacket:
    """Helper: oracle packet with a CONFLICT/CONTRADICT result."""
    r = OracleResult(
        oracle="conflict_oracle",
        probability=0.9,
        polarity=OraclePolarity.CONTRADICT,
        target=OracleTarget.CONFLICT,
    )
    return OraclePacket(
        candidate_id="m1",
        results=[r],
        role_logits={},
        combined_probability=0.5,
        uncertainty=0.0,
    )


def test_contradiction_refuses_under_current_intent() -> None:
    """Contradiction interrupts CURRENT assertion -> REFUSE."""
    w = ContradictionWarden()
    v = w.evaluate(
        WardenContext(
            candidate_id="m1",
            intent=QueryIntent.CURRENT,
            oracle_packet=_packet_with_conflict(),
        )
    )
    assert v.decision is WardenDecision.REFUSE


def test_contradiction_flags_under_historical_intent() -> None:
    """Contradiction under HISTORICAL intent -> FLAG 'conflict'."""
    w = ContradictionWarden()
    v = w.evaluate(
        WardenContext(
            candidate_id="m1",
            intent=QueryIntent.HISTORICAL,
            oracle_packet=_packet_with_conflict(),
        )
    )
    assert v.decision is WardenDecision.FLAG
    assert v.label == "conflict"


def test_contradiction_admits_when_no_contradiction() -> None:
    """No contradiction -> ADMIT."""
    w = ContradictionWarden()
    v = w.evaluate(WardenContext(candidate_id="m1", intent=QueryIntent.CURRENT))
    assert v.decision is WardenDecision.ADMIT


# --- temporal_assertion_verdict ---------------------------------------------

def test_temporal_verdict_flags_world_ended_and_future_never_refuses() -> None:
    from menhir.domain.temporal import TemporalRole
    from menhir.domain.truth.labels import WardenLabel
    from menhir.domain.warden import temporal_assertion_verdict

    ended = temporal_assertion_verdict(TemporalRole.EXPIRED_WORLD, QueryIntent.CURRENT)
    assert ended.decision is WardenDecision.FLAG and ended.label is WardenLabel.HISTORICAL
    future = temporal_assertion_verdict(TemporalRole.FUTURE, QueryIntent.CURRENT)
    assert future.decision is WardenDecision.FLAG and future.label is WardenLabel.FUTURE
    assert temporal_assertion_verdict(TemporalRole.NOT_YET_VALID, QueryIntent.CURRENT).decision is WardenDecision.REFUSE


def test_only_affirmative_oracle_conflict_can_refuse_but_mandatory_blocks_remain():
    from menhir.domain.warden import OracleAdmissionWarden

    results = [
        OracleResult("failed", 1.0, failed=True, target=OracleTarget.CONFLICT,
                     polarity=OraclePolarity.CONTRADICT),
        OracleResult("uncertain", 1.0, confidence=0.0, target=OracleTarget.CURRENTNESS,
                     polarity=OraclePolarity.CONTRADICT),
    ]
    packet = OraclePacket("c", results, {}, 0.5, 1.0)
    ctx = WardenContext("c", oracle_packet=packet)
    assert OracleAdmissionWarden().evaluate(ctx).decision is WardenDecision.ADMIT
    assert ContradictionWarden().evaluate(ctx).decision is WardenDecision.ADMIT
    ctx = WardenContext("c", oracle_packet=packet, recorded_conflict=True)
    assert ContradictionWarden().evaluate(ctx).decision is WardenDecision.REFUSE
    for blocked in (1.0, float("nan"), float("inf")):
        packet.role_logits["blocked"] = blocked
        assert OracleAdmissionWarden().evaluate(ctx).decision is WardenDecision.REFUSE


class TestWardenChainAndConflictIntent:
    def test_contradiction_warden_uses_conflict_intent_reason(self):
        from menhir.domain.truth.labels import WardenLabel
        from menhir.domain.warden import ContradictionWarden

        ctx = WardenContext(
            candidate_id="c1",
            intent=QueryIntent.CONFLICT,
            recorded_conflict=True,
        )
        verdict = ContradictionWarden().evaluate(ctx)
        assert verdict.decision is WardenDecision.FLAG
        assert verdict.label is WardenLabel.CONFLICT
        assert verdict.reason == "contradiction under conflict intent"

    def test_chain_attenuate_preserves_flag_label_and_refuse_wins_over_attenuate(self):
        from menhir.domain.truth.labels import WardenLabel
        from menhir.domain.warden import WardenVerdict

        class _FixedWarden:
            def __init__(self, name: str, verdict: WardenVerdict):
                self.name = name
                self._verdict = verdict

            def evaluate(self, _ctx: WardenContext) -> WardenVerdict:
                return self._verdict

        flag_w = _FixedWarden("flag_w", WardenVerdict(
            WardenDecision.FLAG, "flag_w", label=WardenLabel.HISTORICAL,
        ))
        flag_w2 = _FixedWarden("flag_w2", WardenVerdict(
            WardenDecision.FLAG, "flag_w2", label=WardenLabel.CONFLICT,
        ))
        atten_w = _FixedWarden("atten_w", WardenVerdict(
            WardenDecision.ATTENUATE, "atten_w", factor=0.5,
        ))
        refuse_w = _FixedWarden("refuse_w", WardenVerdict(
            WardenDecision.REFUSE, "refuse_w", reason="blocked",
        ))
        ctx = WardenContext(candidate_id="c1")

        # ATTENUATE + FLAG preserves the FLAG qualifier while keeping ATTENUATE decision & factor.
        combined = WardenChain([atten_w, flag_w]).evaluate(ctx)
        assert combined.decision is WardenDecision.ATTENUATE
        assert combined.label is WardenLabel.HISTORICAL
        assert combined.factor == 0.5

        # FLAG tie preserves the first qualifier in chain order.
        tied = WardenChain([flag_w, flag_w2]).evaluate(ctx)
        assert tied.decision is WardenDecision.FLAG
        assert tied.label is WardenLabel.HISTORICAL

        # REFUSE beats ATTENUATE.
        refused = WardenChain([atten_w, refuse_w]).evaluate(ctx)
        assert refused.decision is WardenDecision.REFUSE

    def test_scope_keys_matches_canonical_scope_dimensions(self):
        from menhir.domain.oracles import SCOPE_KEYS
        from menhir.domain.scope import SCOPE_DIMENSIONS

        assert SCOPE_KEYS == SCOPE_DIMENSIONS
