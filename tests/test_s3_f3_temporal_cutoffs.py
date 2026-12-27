"""F3: request clocks, bitemporal cutoffs and non-current output."""
from datetime import datetime, timedelta, timezone

import pytest

from menhir.domain import temporal as clocks
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, OraclePolarity, QueryContext
from menhir.domain.temporal import FactTemporal, InvalidTemporalCutoff, RecallTemporalContext, TemporalRole
from menhir.domain.truth.labels import WardenLabel
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.recall_policies import _build_temporal_facts
from menhir.services.recall_service import RecallService
from menhir.services.retrieval_oracles import TemporalOracle
from menhir.services.scoring_service import ScoringService

NOW = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)


def test_request_cutoff_and_candidate_bounds_are_not_equivalent():
    with pytest.raises(InvalidTemporalCutoff):
        clocks.temporal_role(FactTemporal(valid_at="2026-01-01"), as_of="2026-02-30", now=NOW)
    assert clocks.temporal_role(FactTemporal(valid_at="bad"), now=NOW) is TemporalRole.INVALID_BOUNDS
    assert clocks.temporal_role(FactTemporal(valid_at=""), now=NOW) is TemporalRole.UNKNOWN
    assert not clocks.is_current_belief(FactTemporal(valid_at="2026-06-16"), now=NOW)


def test_date_cutoff_includes_entire_utc_day_and_preserves_explicit_offsets():
    same_day = FactTemporal(valid_at="2026-06-14T23:59:59.999999+00:00")
    next_day = FactTemporal(valid_at="2026-06-15T00:00:00+00:00")
    assert clocks.is_valid_at(same_day, "2026-06-14")
    assert not clocks.is_valid_at(next_day, "2026-06-14")
    assert clocks.is_valid_at(next_day, "2026-06-14T19:00:00-05:00")
    assert clocks.temporal_role(next_day, as_of="2026-06-14", now=NOW) is TemporalRole.NOT_YET_VALID


def test_later_correction_does_not_rewrite_belief_history_but_unknown_sentinel_cannot_assert():
    fact = FactTemporal(valid_at="2026-05-01", created_at="2026-05-03", expired_at="2026-06-01")
    assert clocks.temporal_role(fact, now=NOW) is TemporalRole.HISTORICAL
    assert clocks.temporal_role(fact, as_of="2026-05-31", now=NOW) is TemporalRole.CURRENT
    assert clocks.was_known_at(fact, "2026-05-31")
    assert not clocks.was_known_at(fact, "2026-06-01")
    legacy = FactTemporal(valid_at="2026-05-01", expired_at="superseded")
    assert clocks.temporal_role(legacy, now=NOW) is TemporalRole.HISTORICAL
    assert clocks.temporal_role(legacy, as_of="2026-05-31", now=NOW) is TemporalRole.INVALID_BOUNDS


@pytest.mark.asyncio
async def test_assertion_pipeline_keeps_late_knowledge_out_of_belief_but_not_world():
    engine = AssertionPipeline(LogSpaceOracleCombiner(), auto_intent=False)
    facts = [
        CandidateMemory("later-known", "claim", {"valid_at": "2026-05-01", "created_at": "2026-06-01"}),
        CandidateMemory("prior-belief", "claim", {"valid_at": "2026-05-01", "created_at": "2026-05-05",
                                                "invalid_at": "2026-05-20", "expired_at": "2026-06-01"}),
    ]
    belief = await engine.run(QueryContext(
        "belief", intent="any", temporal=RecallTemporalContext.capture("2026-05-31", knowledge_only=True, now=NOW)
    ), facts)
    assert {row.candidate_id for row in belief.refused} == {"later-known"}
    assert {row.candidate_id for row in belief.admitted} == {"prior-belief"}
    world = await engine.run(QueryContext(
        "world", intent="any", temporal=RecallTemporalContext.capture("2026-05-31", now=NOW, world_only=True)
    ), facts)
    assert "later-known" in {row.candidate_id for row in world.admitted}
    assert "prior-belief" not in {row.candidate_id for row in world.admitted}
    assert not clocks.is_valid_at(FactTemporal(valid_at="2026-05-01", invalid_at="2026-05-20"), "2026-05-31")


@pytest.mark.asyncio
async def test_default_recall_has_one_clock_and_explicit_future_is_flagged_in_public_output(
    monkeypatch, stub_graphiti_client, stub_memory_graph_adapter,
):
    from menhir.mcp.formatters_memory import _compact_scored_item
    from menhir.services.context_builder import _source_time_lines

    calls = []
    def clock():
        calls.append(NOW)
        return NOW

    monkeypatch.setattr(clocks, "temporal_now", clock)
    stub_graphiti_client.search_scored_results = [("past", "old", 0.9), ("future", "future", 0.8), ("bad", "bad", 0.7)]
    stub_memory_graph_adapter.candidate_metadata = [
        {"uuid": uuid, "name": uuid, "valid_at": when, "created_at": "2026-05-01",
         "scope": "PERSISTENT", "freshness": "ACTIVE", "type": "SEMANTIC", "content": uuid}
        for uuid, when in (("past", "2026-05-01"), ("future", "2026-06-16"), ("bad", "invalid"))
    ]
    monkeypatch.setattr(stub_memory_graph_adapter, "fetch_temporal_facts", lambda ids, **kwargs: [
        {"node_uuid": "future", "fact": "future edge", "valid_at": "2026-06-16", "created_at": "2026-05-01"},
        {"node_uuid": "future", "fact": "malformed edge", "valid_at": "bad", "created_at": "2026-06-01"},
    ])
    svc = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                        scoring_service=ScoringService())
    current = await svc.recall("show current plans", trace=True)
    # Ordinary recall labels future-dated memories instead of dropping them.
    assert [row.uuid for row in current.results] == ["past", "future"]
    plain_future = next(row for row in current.results if row.uuid == "future")
    assert plain_future.warden_label is WardenLabel.FUTURE and not plain_future.is_scalar_authority
    [plain_edge] = plain_future.temporal_facts
    assert plain_edge.temporal_role == "future" and not plain_edge.is_current_belief
    assert calls == [NOW]
    scheduled = await svc.recall("show plans as of 2026-06-16", trace=True)
    assert {row.uuid for row in scheduled.results} == {"past", "future"}
    future = next(row for row in scheduled.results if row.uuid == "future")
    assert future.warden_label is WardenLabel.FUTURE and not future.is_scalar_authority
    assert _compact_scored_item(future)["warden_label"] == "future"
    [edge] = future.temporal_facts
    assert edge.temporal_role == "future" and not edge.is_current_belief
    from dataclasses import asdict
    from menhir.api.routes_support_recall import RecallTemporalFact
    api_fact = RecallTemporalFact(**asdict(edge))
    assert api_fact.temporal_role == "future" and not api_fact.is_current_belief
    assert "future" in " ".join(_source_time_lines(future))
    assert calls == [NOW, NOW]


def test_bad_facts_never_consume_valid_fact_budget_and_future_cannot_score_current():
    rows = [
        {"node_uuid": "m", "fact": str(i), "created_at": f"2026-06-{i:02d}", "valid_at": "bad"}
        for i in range(1, 7)
    ]
    rows.append({"node_uuid": "m", "fact": "valid", "created_at": "2026-01-01", "valid_at": "2026-01-02"})
    ctx = RecallTemporalContext.capture(now=NOW)
    assert [fact.fact for fact in _build_temporal_facts(rows, temporal=ctx)["m"]] == ["valid"]
    result = TemporalOracle().evaluate(
        QueryContext("what", intent="any", temporal=ctx), CandidateMemory("future", "x", {"valid_at": "2026-06-16"})
    )
    # Future-dated on ordinary recall is labeled FUTURE: the oracle is neutral, never a currentness claim.
    assert result.polarity is OraclePolarity.MISSING and result.note == "future"


def test_temporal_role_future_valid_at_without_cutoff_is_future_not_not_yet_valid():
    fact = FactTemporal(valid_at="2026-06-16", created_at="2026-05-01")
    assert clocks.temporal_role(fact, now=NOW) is TemporalRole.FUTURE
    # An explicit cutoff before the start keeps the exclusion; an explicit future cutoff is FUTURE.
    assert clocks.temporal_role(fact, as_of="2026-06-01", now=NOW) is TemporalRole.NOT_YET_VALID
    assert clocks.temporal_role(fact, as_of="2026-07-01", now=NOW) is TemporalRole.FUTURE


def _plain_recall_service(stub_graphiti_client, stub_memory_graph_adapter, rows):
    stub_graphiti_client.search_scored_results = [(uuid, uuid, 0.9 - i / 10) for i, (uuid, _) in enumerate(rows)]
    stub_memory_graph_adapter.candidate_metadata = [
        {"uuid": uuid, "name": uuid, "created_at": "2026-05-01", "scope": "PERSISTENT",
         "freshness": "ACTIVE", "type": "SEMANTIC", "content": uuid, **extra}
        for uuid, extra in rows
    ]
    return RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                         scoring_service=ScoringService())


@pytest.mark.asyncio
async def test_plain_recall_returns_future_memory_labeled_future(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    future_start = (datetime.now(timezone.utc) + timedelta(days=400)).isoformat()
    svc = _plain_recall_service(stub_graphiti_client, stub_memory_graph_adapter,
                                [("now-fact", {"valid_at": "2026-05-01"}), ("later", {"valid_at": future_start})])
    result = await svc.recall("what is planned")
    later = next(row for row in result.results if row.uuid == "later")
    assert later.warden_label is WardenLabel.FUTURE and not later.is_scalar_authority


@pytest.mark.asyncio
async def test_plain_recall_returns_world_ended_memory_flagged_historical(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    svc = _plain_recall_service(stub_graphiti_client, stub_memory_graph_adapter, [
        ("ended", {"valid_at": "2025-01-01", "invalid_at": "2025-06-01"}),
        ("live", {"valid_at": "2025-01-01"}),
    ])
    result = await svc.recall("what is true")
    ended = next(row for row in result.results if row.uuid == "ended")
    assert ended.warden_label is WardenLabel.HISTORICAL and not ended.is_scalar_authority


@pytest.mark.asyncio
async def test_invalid_date_in_query_text_does_not_fail_recall(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    svc = _plain_recall_service(stub_graphiti_client, stub_memory_graph_adapter, [("m", {"valid_at": "2025-01-01"})])
    for text in ("what happened on 2026-02-30", "meeting on 2026-12-17Tuesday"):
        result = await svc.recall(text)
        assert [row.uuid for row in result.results] == ["m"]


def test_ended_world_fact_rows_stay_in_temporal_facts_without_cutoff():
    rows = [{"node_uuid": "m", "fact": "gone", "valid_at": "2025-01-01", "invalid_at": "2025-06-01",
             "created_at": "2025-01-02"}]
    ctx = RecallTemporalContext.capture(now=NOW)
    [plain] = _build_temporal_facts(rows, temporal=ctx, include_invalidated=False)["m"]
    assert plain.temporal_role == "expired_world"
    [ended] = _build_temporal_facts(rows, temporal=ctx, ended=True, include_invalidated=False)["m"]
    assert ended.temporal_role == "ended"
    world = RecallTemporalContext.capture("2025-07-01", now=NOW, world_only=True)
    assert _build_temporal_facts(rows, temporal=world)["m"] == ()
