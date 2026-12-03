"""#1161: recall output must not depend on random uuids or on Neo4j row order when scores tie.

Each test builds the same tie twice, once with the uuids (or the arrival order) swapped, and
asserts the output is identical apart from the uuids themselves.
"""

from __future__ import annotations

import random

import pytest

from menhir.domain.recall import CandidateData, QueryPreset, RetrievalScoreKind
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.recall_policies import _build_temporal_facts
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService
from tests.test_source_memory_lane import _episode_row, _RecordingRepository, _setup


def _candidate(uuid: str, name: str, content: str) -> CandidateData:
    return CandidateData(
        uuid=uuid, name=name, content=content, scope="PERSISTENT", memory_type="SEMANTIC",
        similarity=0.8, last_accessed_days_ago=1.0, edge_count=5, adjacency_score=0.5,
        freshness="ACTIVE",
    )


@pytest.mark.unit
@pytest.mark.parametrize("swap_uuids", [False, True])
@pytest.mark.parametrize("reverse_arrival", [False, True])
def test_scoring_ties_order_by_content_not_uuid_or_arrival(swap_uuids, reverse_arrival) -> None:
    ids = ("u-b", "u-a") if swap_uuids else ("u-a", "u-b")
    candidates = [_candidate(ids[0], "Alpha", "alpha fact"), _candidate(ids[1], "Beta", "beta fact")]
    if reverse_arrival:
        candidates.reverse()
    scored = ScoringService().score_candidates(candidates, QueryPreset.KNOWLEDGE)
    assert scored[0].final_score == scored[1].final_score  # a real tie
    assert [s.name for s in scored] == ["Alpha", "Beta"]


@pytest.mark.unit
def test_scoring_still_ranks_by_final_score_first() -> None:
    low = _candidate("u-a", "Alpha", "alpha fact")
    high = CandidateData(**{**low.__dict__, "uuid": "u-z", "name": "Zed", "similarity": 0.95})
    scored = ScoringService().score_candidates([low, high], QueryPreset.KNOWLEDGE)
    assert [s.name for s in scored] == ["Zed", "Alpha"]


def _fact_rows() -> list[dict[str, object]]:
    # Seven facts from one episode: same created_at, so only content can order them.
    return [
        {"node_uuid": "n1", "fact": f"fact-{c}", "valid_at": None, "invalid_at": None,
         "created_at": "2026-01-01T00:00:00Z", "expired_at": None, "said_at": None}
        for c in "gcaefbd"
    ]


@pytest.mark.unit
def test_temporal_facts_sharing_created_at_are_order_independent() -> None:
    rows = _fact_rows()
    expected = [f.fact for f in _build_temporal_facts(rows)["n1"]]
    rng = random.Random(1161)
    for _ in range(10):
        shuffled = rows[:]
        rng.shuffle(shuffled)
        assert [f.fact for f in _build_temporal_facts(shuffled)["n1"]] == expected
    # The cap of five keeps the same five facts whatever the arrival order.
    assert len(expected) == 5


@pytest.mark.unit
def test_temporal_facts_newest_first_still_wins_over_content() -> None:
    rows = _fact_rows()
    rows.append({**rows[0], "fact": "zzz-newest", "created_at": "2026-02-01T00:00:00Z"})
    assert _build_temporal_facts(rows)["n1"][0].fact == "zzz-newest"


@pytest.mark.unit
def test_fetch_temporal_facts_query_has_total_order() -> None:
    neo = _RecordingRepository()
    MemoryQueryRepository(neo).fetch_temporal_facts(["a"])  # type: ignore[arg-type]
    query = neo.calls[0][0]
    # Undated edges last, matching _build_temporal_facts (DESC alone puts NULL first).
    assert "ORDER BY n.uuid, r.created_at IS NULL, r.created_at DESC, r.fact" in query


@pytest.mark.unit
def test_episode_embedding_query_breaks_cosine_ties_on_content_before_uuid() -> None:
    neo = _RecordingRepository()
    MemoryQueryRepository(neo).search_episode_embeddings([0.1, 0.2], limit=5)  # type: ignore[arg-type]
    query = neo.calls[0][0]
    order = query[query.index("ORDER BY"):]
    assert order.index("n.content") < order.index("n.uuid")
    assert "coalesce(n.reference_time, n.created_at) DESC" in order
    # Same-text, same-time rows from different sessions: spread keeps the first per session.
    assert order.index("n.content") < order.index("n.session_id") < order.index("n.source") < order.index("n.uuid")


@pytest.mark.asyncio
@pytest.mark.parametrize("swap_uuids", [False, True])
async def test_source_memory_display_ties_order_by_content(
    stub_graphiti_client, stub_memory_graph_adapter, swap_uuids
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter)
    ids = ("ep-2", "ep-1") if swap_uuids else ("ep-1", "ep-2")
    stub_memory_graph_adapter.episode_embedding_results = [
        _episode_row(ids[0], "apples are red", "2026-09-02", 0.8),
        _episode_row(ids[1], "bananas are yellow", "2026-09-02", 0.8),
    ]
    svc = RecallService(
        graphiti_client=stub_graphiti_client,
        graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )
    result = await svc.recall(
        "query", tuning=RetrievalTuningConfig(enable_source_memories=True), include_session=True,
    )
    assert [sm.content for sm in result.source_memories] == ["apples are red", "bananas are yellow"]


@pytest.mark.unit
def test_scoring_tie_prefers_higher_retrieval_score_within_one_kind() -> None:
    a = _candidate("u-a", "Alpha", "alpha fact")
    b = CandidateData(**{**_candidate("u-b", "Beta", "beta fact").__dict__, "retrieval_score": 0.9})
    a = CandidateData(**{**a.__dict__, "retrieval_score": 0.4})
    scored = ScoringService().score_candidates([a, b], QueryPreset.KNOWLEDGE)
    assert scored[0].final_score == scored[1].final_score
    assert [s.name for s in scored] == ["Beta", "Alpha"]


@pytest.mark.unit
@pytest.mark.parametrize("reverse_arrival", [False, True])
def test_scoring_tie_does_not_compare_retrieval_scores_across_kinds(reverse_arrival) -> None:
    # A prior of 0.9 and an RRF score of 1.5 are on different scales: the kind name decides, not 1.5 > 0.9.
    rrf = CandidateData(**{**_candidate("u-a", "Alpha", "alpha").__dict__, "retrieval_score": 1.5,
                           "retrieval_score_kind": RetrievalScoreKind.GRAPHITI_RRF})
    prior = CandidateData(**{**_candidate("u-b", "Beta", "beta").__dict__, "retrieval_score": 0.9,
                             "retrieval_score_kind": RetrievalScoreKind.SOURCE_PRIOR})
    pair = [prior, rrf] if reverse_arrival else [rrf, prior]
    scored = ScoringService().score_candidates(pair, QueryPreset.KNOWLEDGE)
    assert scored[0].final_score == scored[1].final_score
    expected = sorted([rrf, prior], key=lambda c: c.retrieval_score_kind.value)
    assert [s.name for s in scored] == [c.name for c in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("swap_uuids", [False, True])
async def test_recall_history_ties_order_by_content(
    stub_graphiti_client, stub_memory_graph_adapter, swap_uuids
) -> None:
    ids = ("ep-2", "ep-1") if swap_uuids else ("ep-1", "ep-2")
    stub_memory_graph_adapter.episode_embedding_results = [
        _episode_row(ids[0], "apples are red", "2026-09-02", 0.8),
        _episode_row(ids[1], "bananas are yellow", "2026-09-02", 0.8),
    ]
    svc = RecallService(
        graphiti_client=stub_graphiti_client,
        graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )
    result = await svc.recall_history("fruit colours")
    assert [sm.content for sm in result.memories] == ["apples are red", "bananas are yellow"]
