"""C12 tests exercise Warden composition through the real assertion entry point."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, OracleResult, QueryContext
from menhir.domain.temporal import RecallTemporalContext
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.warden import WardenChain, WardenContext, WardenDecision, WardenVerdict
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.oracle_executor import OracleExecutor


@dataclass
class _Rule:
    name: str
    verdicts: dict[str, WardenVerdict]

    def evaluate(self, context: WardenContext) -> WardenVerdict:
        return self.verdicts.get(context.candidate_id, WardenVerdict(WardenDecision.ADMIT, self.name))


class _Score:
    name = "scored"

    def evaluate(self, query, candidate):
        return OracleResult(self.name, float(candidate.metadata.get("score", 0.5)))


def test_warden_chain_keeps_first_label_and_factors_and_does_not_alias() -> None:
    rules = [
        _Rule("date", {"a": WardenVerdict(WardenDecision.FLAG, "date", label=WardenLabel.HISTORICAL)}),
        _Rule("context", {"a": WardenVerdict(WardenDecision.FLAG, "context", label=WardenLabel.CONFLICT)}),
        _Rule("damp-a", {"a": WardenVerdict(WardenDecision.ATTENUATE, "damp-a", factor=0.5)}),
        _Rule("damp-b", {"a": WardenVerdict(WardenDecision.ATTENUATE, "damp-b", factor=0.2)}),
    ]
    chain = WardenChain(rules)
    rules.clear()
    verdict = chain.evaluate(WardenContext("a"))
    assert verdict.decision is WardenDecision.ATTENUATE
    assert verdict.label is WardenLabel.HISTORICAL  # existing chain order, not a new priority
    assert verdict.factor == 0.1

    chain.wardens.append(_Rule("scope", {"a": WardenVerdict(WardenDecision.REFUSE, "scope")}))
    refused = chain.evaluate(WardenContext("a"))
    assert refused.decision is WardenDecision.REFUSE
    assert refused.label is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second",
    [(WardenLabel.HISTORICAL, WardenLabel.CONFLICT), (WardenLabel.CONFLICT, WardenLabel.HISTORICAL)],
)
async def test_assertion_tied_flags_keep_chain_order_and_summarize_only_decisions(first, second) -> None:
    rules = [
        _Rule("first", {"sample": WardenVerdict(WardenDecision.FLAG, "first", reason="detail A", label=first)}),
        _Rule("second", {"sample": WardenVerdict(WardenDecision.FLAG, "second", reason="detail B", label=second)}),
    ]
    pipe = AssertionPipeline(LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), wardens=rules)
    out = await pipe.run(QueryContext("sample"), [CandidateMemory("sample", "sample")])

    assert len(out.flagged) == 1
    assert out.flagged[0].label is first
    assert out.flagged[0].reason == "first:flag; second:flag"


@pytest.mark.asyncio
@pytest.mark.parametrize("contradiction_interrupt", [False, True])
async def test_assertion_explicit_empty_wardens_keeps_safety_defaults(contradiction_interrupt) -> None:
    pipe = AssertionPipeline(
        LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), wardens=[],
        contradiction_interrupt=contradiction_interrupt,
    )
    default_summary = "scope:admit; oracle_admission:admit"
    if contradiction_interrupt:
        default_summary += "; contradiction:admit"
    out = await pipe.run(QueryContext("sample"), [CandidateMemory("sample", "sample")])

    assert len(out.admitted) == 1
    assert out.admitted[0].reason == default_summary


@pytest.mark.asyncio
async def test_assertion_reranks_damped_rows_and_keeps_refusal_slots_and_ties() -> None:
    rules = [
        _Rule("qualify", {"a": WardenVerdict(WardenDecision.FLAG, "qualify", label=WardenLabel.HISTORICAL)}),
        _Rule("damp", {"a": WardenVerdict(WardenDecision.ATTENUATE, "damp", factor=0.1)}),
        _Rule("scope", {"b": WardenVerdict(WardenDecision.REFUSE, "scope")}),
    ]
    pipe = AssertionPipeline(LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), wardens=rules)
    rows = [CandidateMemory("a", "a", {"score": 1}), CandidateMemory("b", "b", {"score": 0.7}),
            CandidateMemory("c", "c", {"score": 0.5}), CandidateMemory("d", "d", {"score": 0.5})]
    out = await pipe.run(QueryContext("sample"), rows)
    assert [row.candidate_id for row in out.ranked] == ["c", "b", "d", "a"]
    assert [(row.candidate_id, row.rank) for row in out.refused] == [("b", 1)]
    assert [row.candidate_id for row in out.admitted] == ["c", "d"]
    assert out.flagged[0].label is WardenLabel.HISTORICAL
    assert out.flagged[0].decision is WardenDecision.ATTENUATE
    assert out.flagged[0].score < out.admitted[0].score


@pytest.mark.asyncio
async def test_temporal_fallback_qualifies_without_undoing_attenuation() -> None:
    only_damp = [_Rule("damp", {"former": WardenVerdict(WardenDecision.ATTENUATE, "damp", factor=0.25)})]
    pipe = AssertionPipeline(LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), wardens=only_damp)
    query = QueryContext("sample", temporal=RecallTemporalContext.capture("2026-02-01", world_only=True))
    rows = [CandidateMemory("former", "former", {"valid_at": "2026-01-01", "invalid_at": "2026-01-02"})]
    out = await pipe.run(query, rows)
    assert out.flagged[0].decision is WardenDecision.ATTENUATE
    assert out.flagged[0].label is WardenLabel.HISTORICAL
    assert out.flagged[0].score == 0.25


@pytest.mark.parametrize("group", [None, " ", "group"])
@pytest.mark.asyncio
async def test_auto_resolved_warning_survives_cleared_active_group(group) -> None:
    pipe = AssertionPipeline(
        LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), contradiction_interrupt=True,
    )
    c = CandidateMemory("a", "a", {"conflict_group_id": group, "conflict_status": "auto-resolved"})
    out = await pipe.run(QueryContext("sample"), [c])
    assert not out.refused
    assert out.ranked[0].label is WardenLabel.UNSETTLED_CONFLICT


@pytest.mark.parametrize("status", ["unresolved", "pending_llm_review"])
@pytest.mark.asyncio
async def test_active_conflict_status_requires_a_nonblank_group(status) -> None:
    pipe = AssertionPipeline(
        LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), contradiction_interrupt=True,
    )
    row = CandidateMemory("a", "a", {"conflict_group_id": " ", "conflict_status": status})
    out = await pipe.run(QueryContext("sample"), [row])
    assert not out.refused
    assert out.ranked[0].label is None


@pytest.mark.parametrize("group", ["group", 7, 0])
@pytest.mark.asyncio
async def test_unresolved_conflict_with_any_present_group_is_refused(group) -> None:
    pipe = AssertionPipeline(
        LogSpaceOracleCombiner(), executor=OracleExecutor([_Score()]), contradiction_interrupt=True,
    )
    row = CandidateMemory("a", "a", {"conflict_group_id": group, "conflict_status": "unresolved"})
    out = await pipe.run(QueryContext("sample"), [row])
    assert [r.candidate_id for r in out.refused] == ["a"]


@pytest.mark.asyncio
async def test_assertion_filters_extra_results_and_uses_first_consistent_snapshot() -> None:
    class _Executor:
        async def evaluate(self, query, candidates):
            assert [(c.id, c.content) for c in candidates] == [("first", "one")]
            return {"first": [OracleResult("test", 0.5)], "unrequested": [OracleResult("test", 1)]}

    pipe = AssertionPipeline(LogSpaceOracleCombiner(), executor=_Executor(), contradiction_interrupt=True)
    rows = [
        CandidateMemory("first", "one", {"conflict_group_id": "g", "conflict_status": "auto-resolved"}),
        CandidateMemory("first", "two"),
    ]
    out = await pipe.run(QueryContext("sample"), rows)
    assert list(out.packets) == ["first"]
    assert [row.label for row in out.flagged] == [WardenLabel.UNSETTLED_CONFLICT]


@pytest.mark.asyncio
async def test_prefetch_adds_only_requested_candidates_to_scoring() -> None:
    async def prefetch(query, candidates):
        return [*candidates, CandidateMemory("additional", "unrequested")]

    ex = OracleExecutor([_Score()], prefetch=prefetch)
    out = await ex.evaluate(QueryContext("sample"), [CandidateMemory("first", "first")])
    assert list(out) == ["first"]


@pytest.mark.parametrize("marker", [{"erased_at": "2026-05-01"}, {"processing_substage": "deleted_by_user"}])
@pytest.mark.asyncio
async def test_positive_tombstone_is_handled_without_oracle_work(marker) -> None:
    class _Recorder:
        async def evaluate(self, query, candidates):
            assert [c.id for c in candidates] == ["ordinary"]
            return {"ordinary": [OracleResult("test", 0.5)]}

    pipe = AssertionPipeline(LogSpaceOracleCombiner(), executor=_Recorder())
    out = await pipe.run(QueryContext("sample"), [
        CandidateMemory("removed", "placeholder"),
        CandidateMemory("ordinary", "ordinary"),
        CandidateMemory("removed", "placeholder", marker),
    ])
    assert list(out.packets) == ["ordinary"]
    assert [(r.candidate_id, r.reason) for r in out.refused] == [("removed", "erasure:refuse")]
