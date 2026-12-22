"""R0 retrieval observability — unit tests for the inline trace.

Covers the two surfaces:
- ScoringService.score_candidates(trace=...) — the floor-capture meat (which
  candidates survived the source-aware floor, with score parts + rank).
- RecallService.recall(trace=...) — end-to-end assembly + the default-off
  no-op contract (production path unchanged unless a caller opts in).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from menhir.domain.recall import CandidateData, QueryPreset, RecallResult
from menhir.domain.retrieval_trace_models import CandidateTrace, RetrievalTrace, ScoringTrace
from menhir.domain.retrieval_tuning import CandidateSource, KeywordOnlyEntityHits
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService


def _make_candidate(**overrides: object) -> CandidateData:
    defaults = dict(
        uuid="node-1",
        name="test",
        content="some content",
        scope="PERSISTENT",
        memory_type="SEMANTIC",
        similarity=0.8,
        last_accessed_days_ago=1.0,
        edge_count=5,
        adjacency_score=0.5,
        freshness="ACTIVE",
    )
    defaults.update(overrides)
    return CandidateData(**defaults)


# --- ScoringService trace ---------------------------------------------------


@pytest.mark.unit
def test_score_trace_defaults_to_none_and_is_noop() -> None:
    """trace defaults to None and produces identical results to omitting it."""
    svc = ScoringService()
    candidates = [
        _make_candidate(uuid="a", similarity=0.7, edge_count=3),
        _make_candidate(uuid="b", similarity=0.5, edge_count=8),
    ]
    without = svc.score_candidates(candidates, QueryPreset.KNOWLEDGE)
    with_none = svc.score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=None)

    assert [r.uuid for r in without] == [r.uuid for r in with_none]
    assert [r.final_score for r in without] == [r.final_score for r in with_none]


@pytest.mark.unit
def test_score_trace_records_survivors_with_rank_and_parts() -> None:
    svc = ScoringService()
    candidates = [
        _make_candidate(uuid="low", similarity=0.2, edge_count=0, adjacency_score=0.0),
        _make_candidate(uuid="high", similarity=0.9, edge_count=10, adjacency_score=1.0),
    ]
    trace = ScoringTrace()
    results = svc.score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=trace)

    survivors = [c for c in trace.candidates if c.survived_floor]
    assert {c.uuid for c in survivors} == {"low", "high"}
    # Ranks follow the sorted result order, contiguous from 0.
    by_uuid = {c.uuid: c for c in survivors}
    assert by_uuid["high"].rank == 0
    assert by_uuid["low"].rank == 1
    # Score parts + final score are carried for survivors and match the result.
    result_by_uuid = {r.uuid: r for r in results}
    for c in survivors:
        assert c.score_parts is not None
        assert c.score_parts == result_by_uuid[c.uuid].breakdown
        assert c.final_score == result_by_uuid[c.uuid].final_score


@pytest.mark.unit
def test_score_trace_records_floored_vector_candidate() -> None:
    """A vector candidate below the floor is recorded, not silently dropped."""
    svc = ScoringService()
    candidates = [
        _make_candidate(uuid="keep", similarity=0.5, source=CandidateSource.VECTOR),
        _make_candidate(uuid="drop", similarity=0.05, source=CandidateSource.VECTOR),
    ]
    trace = ScoringTrace()
    results = svc.score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=trace)

    assert [r.uuid for r in results] == ["keep"]
    dropped = next(c for c in trace.candidates if c.uuid == "drop")
    assert dropped.survived_floor is False
    assert dropped.score_parts is None
    assert dropped.final_score is None
    assert dropped.rank is None
    assert dropped.similarity == 0.05


@pytest.mark.unit
def test_score_trace_floor_is_source_aware() -> None:
    """BM25 below the floor survives (exempt); vector below the floor does not."""
    svc = ScoringService()
    candidates = [
        _make_candidate(uuid="vec_low", similarity=0.05, source=CandidateSource.VECTOR),
        _make_candidate(uuid="bm25_low", similarity=0.05, source=CandidateSource.BM25),
    ]
    trace = ScoringTrace()
    svc.score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=trace)

    by_uuid = {c.uuid: c for c in trace.candidates}
    assert by_uuid["bm25_low"].survived_floor is True
    assert by_uuid["bm25_low"].source == CandidateSource.BM25
    assert by_uuid["vec_low"].survived_floor is False


@pytest.mark.unit
def test_score_trace_records_all_floored_even_when_empty() -> None:
    """When every candidate is floored, results are empty but the trace records them."""
    svc = ScoringService()
    candidates = [
        _make_candidate(uuid="a", similarity=0.01, source=CandidateSource.VECTOR),
        _make_candidate(uuid="b", similarity=0.05, source=CandidateSource.VECTOR),
    ]
    trace = ScoringTrace()
    results = svc.score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=trace)

    assert results == []
    assert {c.uuid for c in trace.candidates} == {"a", "b"}
    assert all(c.survived_floor is False for c in trace.candidates)


# --- RecallService trace ----------------------------------------------------


def _setup(stub_graphiti_client, stub_memory_graph_adapter, *, sims=(0.85, 0.65)) -> None:
    last_accessed = datetime.now(timezone.utc) - timedelta(hours=1)
    stub_graphiti_client.search_scored_results = [
        ("entity-1", "Test Entity", sims[0]),
        ("entity-2", "Another Entity", sims[1]),
    ]
    stub_memory_graph_adapter.candidate_metadata = [
        {
            "uuid": "entity-1", "name": "Test Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "test content", "summary": None,
            "last_accessed": last_accessed, "edge_count": 5, "sharpness": 0.5,
            "freshness": "ACTIVE", "user_flagged": False,
        },
        {
            "uuid": "entity-2", "name": "Another Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "other content", "summary": None,
            "last_accessed": last_accessed, "edge_count": 2, "sharpness": 0.3,
            "freshness": "ACTIVE", "user_flagged": False,
        },
    ]


def _service(stub_graphiti_client, stub_memory_graph_adapter) -> RecallService:
    return RecallService(
        graphiti_client=stub_graphiti_client,
        graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_trace_off_by_default(
    stub_graphiti_client, stub_memory_graph_adapter
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter)
    svc = _service(stub_graphiti_client, stub_memory_graph_adapter)

    result = await svc.recall("test query")

    assert isinstance(result, RecallResult)
    assert result.trace is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_trace_populated_when_requested(
    stub_graphiti_client, stub_memory_graph_adapter
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter)
    svc = _service(stub_graphiti_client, stub_memory_graph_adapter)

    result = await svc.recall("test query", trace=True)

    assert isinstance(result.trace, RetrievalTrace)
    tr = result.trace
    assert tr.query == "test query"
    assert tr.preset == QueryPreset.KNOWLEDGE.value
    # Phase timings are surfaced, including the total.
    assert "total" in tr.phases
    assert tr.total_ms == tr.phases["total"]
    assert "vector_search" in tr.phases
    # Both stub candidates are above the floor -> traced as survivors with ranks.
    assert {c.uuid for c in tr.candidates} == {"entity-1", "entity-2"}
    assert all(isinstance(c, CandidateTrace) for c in tr.candidates)
    assert all(c.survived_floor for c in tr.candidates)
    ranks = sorted(c.rank for c in tr.candidates)
    assert ranks == [0, 1]


def test_rerank_floor_preserves_full_pool_prominence() -> None:
    """An excluded tail with the most edges must not change the remaining scores."""
    svc = ScoringService()
    pool = [
        _make_candidate(uuid="head", similarity=0.02, edge_count=3),
        _make_candidate(uuid="tail", similarity=0.8, edge_count=8),
        _make_candidate(uuid="drop", similarity=0.01, edge_count=100),
    ]
    old = svc.score_candidates(pool, QueryPreset.KNOWLEDGE, min_similarity=float("-inf"))
    trace = ScoringTrace()
    scored = svc.score_candidates(pool, QueryPreset.KNOWLEDGE, reranked_uuids=frozenset({"head"}), trace=trace)
    assert scored == [row for row in old if row.uuid != "drop"]
    assert [row.rank for row in trace.candidates] == [0, 1, None]
    assert svc.score_candidates(pool, QueryPreset.KNOWLEDGE, reranked_uuids=frozenset({"head"})) == scored


@pytest.mark.unit
@pytest.mark.parametrize("days", [-8000.0, -1.0, 0.0])
def test_recency_treats_negative_ages_as_fresh_without_overflow(days) -> None:
    result = ScoringService().score_candidates(
        [_make_candidate(last_accessed_days_ago=days)], QueryPreset.RECENT
    )[0]
    assert result.breakdown.recency_bonus == 1.0


@pytest.mark.unit
def test_duplicate_uuid_trace_keeps_metadata_for_each_scored_row() -> None:
    candidates = [
        _make_candidate(uuid="same", name="vector", similarity=0.9, source=CandidateSource.VECTOR, cosine_rank=1),
        _make_candidate(uuid="same", name="bm25", similarity=0.2, source=CandidateSource.BM25, bm25_rank=3),
    ]
    trace = ScoringTrace()
    results = ScoringService().score_candidates(candidates, QueryPreset.KNOWLEDGE, trace=trace)
    assert [r.name for r in results] == ["vector", "bm25"]
    assert [(c.source, c.similarity, c.cosine_rank, c.bm25_rank) for c in trace.candidates] == [
        (CandidateSource.VECTOR, 0.9, 1, None),
        (CandidateSource.BM25, 0.2, None, 3),
    ]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "pending", "degraded"])
async def test_requested_trace_survives_empty_candidate_exits(
    stub_graphiti_client, stub_memory_graph_adapter, mode,
) -> None:
    from unittest.mock import AsyncMock

    stub_graphiti_client.search_scored_results = []
    stub_memory_graph_adapter.candidate_metadata = []
    if mode == "degraded":
        stub_graphiti_client.search_scored = AsyncMock(side_effect=RuntimeError("vector unavailable"))
    else:
        stub_graphiti_client.search_ranked_by_method = AsyncMock(side_effect=RuntimeError("shadow unavailable"))
    svc = _service(stub_graphiti_client, stub_memory_graph_adapter)
    if mode == "pending":
        svc._wait_for_pending_episodes = AsyncMock(return_value=([
            {"uuid": "pending", "name": "Pending", "content": "Pending content", "scope": "PERSISTENT",
             "processing_state": "ENRICHING"},
        ], []))

    result = await svc.recall("test query", trace=True, wait_for_pending=mode == "pending")

    assert result.candidates_evaluated == 0
    assert [row.uuid for row in result.results] == (["pending"] if mode == "pending" else [])
    assert bool(result.search_error) is (mode == "degraded")
    assert isinstance(result.trace, RetrievalTrace)
    assert result.trace.candidates == []
    assert result.trace.total_ms == result.trace.phases["total"]
    assert "vector_search" in result.trace.phases
    assert result.trace.rank_shadow_warning == (
        None if mode == "degraded" else "rank_method_shadow_unavailable:RuntimeError"
    )
    assert (await svc.recall("test query", trace=False)).trace is None


@pytest.mark.unit
def test_exact_scoring_ties_do_not_depend_on_input_order() -> None:
    higher_retrieval = _make_candidate(uuid="b", name="Z", retrieval_score=0.7)
    lower_retrieval = _make_candidate(uuid="a", name="A", retrieval_score=0.2)
    service = ScoringService()
    for candidates in ([higher_retrieval, lower_retrieval], [lower_retrieval, higher_retrieval]):
        rows = service.score_candidates(candidates, QueryPreset.KNOWLEDGE)
        assert rows[0].final_score == rows[1].final_score
        assert [row.uuid for row in rows] == ["b", "a"]


def test_c5_rejects_invalid_thresholds_with_no_candidates() -> None:
    with pytest.raises(ValueError, match="min_similarity"):
        ScoringService().score_candidates([], QueryPreset.KNOWLEDGE, min_similarity=float("inf"))


def test_c5_nan_threshold_matches_default_for_a_reranked_pool() -> None:
    pool = [
        _make_candidate(uuid="head", similarity=0.02),
        _make_candidate(uuid="tail", similarity=0.8),
        _make_candidate(uuid="drop", similarity=0.01),
    ]
    service = ScoringService()
    default_trace, nan_trace = ScoringTrace(), ScoringTrace()
    default = service.score_candidates(
        pool, QueryPreset.KNOWLEDGE, trace=default_trace, reranked_uuids=frozenset({"head"}))
    with_nan = service.score_candidates(
        pool, QueryPreset.KNOWLEDGE, min_similarity=float("nan"), trace=nan_trace,
        reranked_uuids=frozenset({"head"}))
    assert {row.uuid for row in default} == {"head", "tail"}
    assert with_nan == default
    assert nan_trace.candidates == default_trace.candidates


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [float("nan"), None])
async def test_c5_keyword_only_recall_drops_only_the_bad_score_row(
    stub_graphiti_client, stub_memory_graph_adapter, bad, caplog,
) -> None:
    from unittest.mock import AsyncMock

    _setup(stub_graphiti_client, stub_memory_graph_adapter)
    stub_graphiti_client.search_scored = AsyncMock(return_value=KeywordOnlyEntityHits([
        ("entity-1", "Test Entity", 0.10), ("entity-2", "Another Entity", bad),
    ]))
    with caplog.at_level("WARNING"):
        result = await _service(stub_graphiti_client, stub_memory_graph_adapter).recall("test query", trace=True)

    assert "Dropped 1 of 2 entity search rows with a non-finite score" in caplog.text
    assert [row.uuid for row in result.results] == ["entity-1"]
    assert [(row.uuid, row.source) for row in result.trace.candidates] == [("entity-1", CandidateSource.BM25)]
    assert result.trace.candidates[0].contributing_sources == {CandidateSource.BM25}
    assert "keyword-only entity search" in result.note
    assert stub_graphiti_client.ranked_by_method_calls[-1]["methods"] == ["bm25"]


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf"), None, "unavailable"])
@pytest.mark.parametrize("bypass", [False, True])
def test_c5_rejects_bad_vector_scores_but_preserves_independent_sources(invalid, bypass) -> None:
    trace = ScoringTrace()
    candidates = [
        _make_candidate(uuid="vector", similarity=invalid, source=CandidateSource.VECTOR),
        _make_candidate(uuid="facet-tag", similarity=invalid, source=CandidateSource.VECTOR,
                        contributing_sources=frozenset({CandidateSource.VECTOR, CandidateSource.FACET})),
        _make_candidate(uuid="facet-primary", similarity=invalid, source=CandidateSource.FACET),
        _make_candidate(uuid="finite-facet", similarity=0.01, source=CandidateSource.FACET),
        _make_candidate(uuid="fused", similarity=invalid, source=CandidateSource.VECTOR,
                        contributing_sources=frozenset({CandidateSource.VECTOR, CandidateSource.BM25})),
        _make_candidate(uuid="bm25", similarity=invalid, source=CandidateSource.BM25),
        _make_candidate(uuid="finite", similarity=0.01, source=CandidateSource.VECTOR),
    ]
    out = ScoringService().score_candidates(
        candidates, QueryPreset.KNOWLEDGE, trace=trace,
        reranked_uuids=frozenset({"vector", "finite"}) if bypass else None,
    )
    expected = {"fused", "bm25", "finite-facet"}
    assert {item.uuid for item in out} == (expected | {"finite"} if bypass else expected)
    assert all(item.breakdown.semantic_similarity == 0 for item in out if item.uuid in {"bm25", "fused"})
    dropped = {item.uuid: item for item in trace.candidates if not item.survived_floor}
    assert {"facet-tag", "facet-primary", "vector"} <= dropped.keys()
    assert all(dropped[uuid].similarity == 0.0 for uuid in ("facet-tag", "facet-primary", "vector"))


@pytest.mark.asyncio
@pytest.mark.parametrize("file_support", [False, True])
async def test_c5_invalid_retrieval_is_only_recovered_by_independent_file_context(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, file_support,
) -> None:
    from unittest.mock import AsyncMock

    _setup(stub_graphiti_client, stub_memory_graph_adapter, sims=(float("nan"), 0.65))
    svc = _service(stub_graphiti_client, stub_memory_graph_adapter)
    monkeypatch.setattr(svc, "_resolve_file_context",
                        AsyncMock(return_value=["entity-1"] if file_support else []))
    result = await svc.recall("test query", file_context="src/example.py", trace=True)
    assert result.trace is not None
    rows = {row.uuid: row for row in result.trace.candidates}
    assert set(rows) == ({"entity-1", "entity-2"} if file_support else {"entity-2"})
    if file_support:
        assert rows["entity-1"].source is CandidateSource.FILE_LINKED
        assert rows["entity-1"].similarity == 0.0


@pytest.mark.parametrize("status, signal", [("UNRESOLVED", 1.0), (123, 0.5)])
def test_c5_conflict_preset_and_non_finite_secondary_score_inputs(status, signal) -> None:
    result = ScoringService().score_candidates(
        [_make_candidate(adjacency_score=float("nan"), last_accessed_days_ago=-1.0,
                         has_conflict=True, conflict_status=status)],
        QueryPreset.CONFLICT,
    )[0]
    assert result.breakdown.adjacency_bonus == 0
    assert result.breakdown.recency_bonus == 1
    assert result.breakdown.conflict_bonus == signal
    assert result.breakdown.delta > 0


def test_c5_trace_contributors_serialize_for_backend() -> None:
    import json
    from dataclasses import asdict

    from menhir.core.backend_shared import _to_jsonable

    trace = RetrievalTrace("query", "knowledge", 1, {"total": 1}, [
        CandidateTrace("id", CandidateSource.VECTOR, 0.8, True,
                       contributing_sources=frozenset({CandidateSource.VECTOR, CandidateSource.BM25})),
    ])
    round_trip = json.loads(json.dumps(_to_jsonable(asdict(trace))))
    assert round_trip["candidates"][0]["contributing_sources"] == ["bm25", "vector"]


def test_c5_explain_emits_only_active_weights_and_no_warden_only_order_score() -> None:
    from types import SimpleNamespace

    from menhir.services.ranking_explain import build_ranking_rows

    items = [SimpleNamespace(uuid="one")]
    packet = SimpleNamespace(
        role_logits={"relevant": 2.0}, contributions={"relevant": 4.0},
        ranking_score=4.0, rationale=["relevant"],
    )
    explain = {"packets": {"one": packet}}
    weights = {"relevant": 2.0, "rerank": 3.0}
    oracle = build_ranking_rows(items, "oracle_only", {}, explain, weights)[0]
    assert oracle.weights == {"relevant": 2.0}
    assert oracle.contributions == {"relevant": 4.0}
    assert oracle.ranking_score == 4.0
    reranked = build_ranking_rows(items, "reranker_only", {"one": 3.5}, explain, weights)[0]
    assert reranked.rerank_logit == 3.5
    assert reranked.role_logits == {"relevant": 2.0}
    assert reranked.weights == reranked.contributions == {}
    assert reranked.ranking_score is None

def test_c5_trace_snapshots_nested_builders_without_changing_python_types() -> None:
    from menhir.domain.retrieval_trace_models import RankingExplainRow

    phases = {"total": 10}
    weights = {"relevant": 1.0}
    rows = [RankingExplainRow("id", 1, "oracle_only", weights=weights)]
    trace = RetrievalTrace("query", "knowledge", 10, phases, [], ranking=rows)
    phases["total"] = 99
    rows.clear()
    weights["relevant"] = 3.0
    assert trace.phases == {"total": 10}
    assert isinstance(trace.ranking, list)
    assert trace.ranking[0].weights == {"relevant": 1.0}


def test_c5_memory_type_policy_controls_recency_decay() -> None:
    rows = ScoringService().score_candidates([
        _make_candidate(uuid="semantic", last_accessed_days_ago=10.0),
        _make_candidate(uuid="spatial", memory_type="SPATIAL", last_accessed_days_ago=10.0),
    ], QueryPreset.RECENT)
    assert [row.uuid for row in rows] == ["spatial", "semantic"]
    assert rows[0].breakdown.recency_bonus > rows[1].breakdown.recency_bonus
