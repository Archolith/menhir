"""Tests for the one-pass oracle combiners (R7)."""

from __future__ import annotations

import pytest

from menhir.domain.oracles import (
    CandidateMemory,
    OraclePolarity,
    OracleResult,
    OracleTarget,
    QueryContext,
)
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.services.oracle_executor import OracleExecutor
from menhir.services.retrieval_oracles import default_oracles


def _r(oracle, target, polarity, *, prob=1.0, fam="semantic") -> OracleResult:
    return OracleResult(oracle=oracle, probability=prob, polarity=polarity, target=target, source_family=fam)


def _rel(oracle="semantic", fam="semantic", prob=1.0) -> OracleResult:
    return _r(oracle, OracleTarget.RELEVANCE, OraclePolarity.SUPPORT, prob=prob, fam=fam)


# --- LogSpaceOracleCombiner (F) --------------------------------------------

def test_logspace_suppresses_superseded_under_current_intent() -> None:
    """A relevant but currentness-contradicted candidate ranks below a clean relevant one."""
    grouped = {
        "current": [_rel(fam="semantic"), _r("temporal", OracleTarget.CURRENTNESS, OraclePolarity.SUPPORT, fam="temporal")],
        "stale": [_rel(fam="semantic"), _r("temporal", OracleTarget.CURRENTNESS, OraclePolarity.CONTRADICT, fam="temporal")],
    }
    ranked, _ = LogSpaceOracleCombiner().rank(QueryContext(text="t", intent="current"), grouped)
    assert ranked == ["current", "stale"]


def test_logspace_surfaces_historical_under_historical_intent() -> None:
    """Under historical intent the superseded candidate (historicality support) ranks up."""
    grouped = {
        "current_only": [_rel(fam="semantic")],
        "historical": [_rel(fam="semantic"), _r("temporal", OracleTarget.HISTORICALITY, OraclePolarity.SUPPORT, fam="temporal")],
    }
    ranked, _ = LogSpaceOracleCombiner().rank(QueryContext(text="t", intent="historical"), grouped)
    assert ranked[0] == "historical"


def test_logspace_blocks_wrong_scope() -> None:
    grouped = {
        "in_scope": [_rel(fam="semantic")],
        "wrong_scope": [_rel(fam="semantic"), _r("scope", OracleTarget.SCOPE, OraclePolarity.CONTRADICT, fam="scope")],
    }
    ranked, packets = LogSpaceOracleCombiner().rank(QueryContext(text="t", intent="current"), grouped)
    assert ranked == ["in_scope", "wrong_scope"]
    assert packets["wrong_scope"].role_logits["blocked"] > 0


def test_logspace_independence_downweights_duplicate_family() -> None:
    """Two same-family supports count for less than two independent-family supports."""
    same = {"c": [_rel(oracle="a", fam="semantic"), _rel(oracle="b", fam="semantic")]}
    indep = {"c": [_rel(oracle="a", fam="semantic"), _rel(oracle="b", fam="structure")]}
    _, p_same = LogSpaceOracleCombiner().rank(QueryContext(text="t"), same)
    _, p_indep = LogSpaceOracleCombiner().rank(QueryContext(text="t"), indep)
    assert p_indep["c"].role_logits["relevant"] > p_same["c"].role_logits["relevant"]


def test_logspace_missing_raises_uncertainty() -> None:
    grouped = {"c": [_rel(), _r("evidence", OracleTarget.RELEVANCE, OraclePolarity.MISSING, fam="evidence")]}
    _, packets = LogSpaceOracleCombiner().rank(QueryContext(text="t"), grouped)
    assert packets["c"].uncertainty > 0


def test_logspace_deterministic() -> None:
    grouped = {"b": [_rel(prob=0.5)], "a": [_rel(prob=0.5)]}
    r1, _ = LogSpaceOracleCombiner().rank(QueryContext(text="t"), grouped)
    r2, _ = LogSpaceOracleCombiner().rank(QueryContext(text="t"), grouped)
    assert r1 == r2 == ["b", "a"]   # equal score -> incoming rank, stable


# --- end-to-end: executor (R4) -> oracles (R6) -> combiner (R7) -------------

@pytest.mark.asyncio
async def test_full_pipeline_ranks_current_over_superseded() -> None:
    ex = OracleExecutor(default_oracles())
    q = QueryContext(text="recall floor behavior", intent="current", repo="menhir")
    cands = [
        CandidateMemory(id="current", content="recall floor is a rank cut",
                        metadata={"repo": "menhir", "valid_at": "2026-06-01", "created_at": "2026-06-01"}),
        CandidateMemory(id="stale", content="recall floor is cosine",
                        metadata={"repo": "menhir", "created_at": "2026-01-01", "expired_at": "2026-02-01"}),
    ]
    grouped = await ex.evaluate(q, cands)
    ranked, packets = LogSpaceOracleCombiner().rank(q, grouped)
    assert ranked[0] == "current"
    # the stale candidate accrued historical mass from the currentness contradiction
    assert packets["stale"].role_logits["historical"] > 0


def test_empty_packet_is_fully_uncertain_and_partial_roles_are_neutral():
    engine = LogSpaceOracleCombiner()
    query = QueryContext("t")
    _, packets = engine.rank(query, {"empty": []})
    assert packets["empty"].uncertainty == 1.0
    assert engine._ranking_score(query, {"relevant": 2.0}) == 2.0


@pytest.mark.parametrize("weight", [float("nan"), float("inf"), -0.1, "1"])
def test_invalid_role_weights_rejected(weight):
    with pytest.raises(ValueError, match="role weights"):
        LogSpaceOracleCombiner({"relevant": weight})


def test_support_respects_family_alpha_and_cap_and_extreme_softmax():
    from menhir.domain.oracle_combiner import FAMILY_ALPHA, MAX_FAMILY_CONTRIBUTION, _softmax

    engine = LogSpaceOracleCombiner()
    query = QueryContext("t")
    _, packets = engine.rank(query, {"single": [_rel()], "many": [_rel(oracle=str(i)) for i in range(64)]})
    assert packets["single"].role_logits["relevant"] == FAMILY_ALPHA["semantic"]
    assert packets["many"].role_logits["relevant"] == MAX_FAMILY_CONTRIBUTION
    assert _softmax([-1e308, 1e308]) == [0.0, 1.0]
    assert sum(_softmax([10, 10, 5])) == pytest.approx(1.0)


def test_overflowing_but_finite_weight_cannot_poison_packet_softmax():
    grouped = {"overflow": [_rel(oracle=str(i)) for i in range(64)]}
    with pytest.raises(ValueError, match="ranking score"):
        LogSpaceOracleCombiner({"relevant": 1.7e308}).rank(QueryContext("t"), grouped)


def test_failed_missing_neutral_and_calibrated_evidence_do_not_dilute_semantic_support():
    from menhir.services.rerank_oracle import logits_of

    eligible = OracleResult("reranker", 0.5, source_family="rerank", log_odds=-1.5)
    invalid = OracleResult("invalid", 0.9, source_family="rerank", log_odds=3.0,
                           target=OracleTarget.SCOPE)
    missing = OracleResult.neutral("semantic", source_family="semantic")
    neutral = OracleResult("neutral", 0.1, polarity=OraclePolarity.NEUTRAL)
    failed = OracleResult("failed", 1.0, failed=True, polarity=OraclePolarity.CONTRADICT)
    rows = [_rel(), eligible, invalid, missing, neutral, failed]
    _, packets = LogSpaceOracleCombiner().rank(QueryContext("t"), {"c": rows})
    assert packets["c"].role_logits["relevant"] == 0.8
    assert packets["c"].role_logits["rerank"] == -1.5
    assert logits_of({"pass": eligible, "invalid": invalid}) == {"pass": -1.5}
    assert packets["c"].uncertainty == 0.5


def test_historical_uplift_uses_family_cap_without_boosting_not_yet_valid_or_known():
    from menhir.services.retrieval_oracles import TemporalOracle

    query = QueryContext("t", intent="historical", as_of_time="2026-01-01T00:00:00+00:00")
    future = TemporalOracle().evaluate(
        query, CandidateMemory("future", "x", {"valid_at": "2027-01-01T00:00:00+00:00"})
    )
    anachronism = TemporalOracle().evaluate(
        query, CandidateMemory("new", "x", {"created_at": "2027-01-01T00:00:00+00:00"})
    )
    stale = _r("temporal", OracleTarget.CURRENTNESS, OraclePolarity.CONTRADICT, fam="temporal")
    engine = LogSpaceOracleCombiner()
    _, packets = engine.rank(query, {"stale": [stale], "many": [stale]*64, "a": [anachronism], "b": [future]})
    assert packets["stale"].role_logits["historical"] == 0.5
    assert packets["many"].role_logits["historical"] == 3.0
    assert packets["a"].role_logits["historical"] == packets["b"].role_logits["historical"] == 0.0
    assert packets["a"].role_logits["current"] < 0 and packets["b"].role_logits["current"] < 0


def test_unrouted_and_zero_weight_evidence_cannot_change_rank():
    rows = [
        _r("safe", OracleTarget.SAFETY, OraclePolarity.SUPPORT),
        _r("conflict", OracleTarget.CONFLICT, OraclePolarity.SUPPORT),
        _r("hist", OracleTarget.HISTORICALITY, OraclePolarity.CONTRADICT),
        _r("evidence", OracleTarget.RELEVANCE, OraclePolarity.CONTRADICT, fam="evidence"),
    ]
    _, packets = LogSpaceOracleCombiner().rank(QueryContext("t"), {"c": rows})
    assert not any(packets["c"].role_logits.values())
    assert len(packets["c"].rationale) == len(rows)
    with pytest.raises(ValueError):
        QueryContext("t", intent="typo")
