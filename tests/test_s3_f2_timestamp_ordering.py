"""S3 F2: sort read-back times by instant, not their string encoding."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.domain.models import FreshnessState, NodeScope, ProcessingState
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.infrastructure.memory_queries_episode_search import EpisodeEmbeddingSearchMixin
from menhir.services.recall_pipeline_history import _memory_admitted
from menhir.services.recall_pipeline_sources import _build_source_memories
from menhir.services.recall_policies import _build_temporal_facts
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

_ROWS = [
    ("late", "late", "2026-07-21T06:00:01.1Z"),
    ("same-b", "b", "2026-07-21T08:00:01+02:00"),
    ("same-a", "a", "2026-07-21T06:00:01Z[UTC]"),
    ("old-offset", "earlier", "2026-07-21T11:00:00+06:00"),
    ("date-only", "no clock", "2026-07-21"),
    ("invalid", "a missing", "garbage"),
    ("missing", "b missing", None),
]


def _wire_rows():
    return [
        {"uuid": uuid, "content": content, "reference_time": stamp, "cosine": 0.9}
        for uuid, content, stamp in _ROWS
    ]


@pytest.mark.asyncio
async def test_history_and_source_memory_share_instant_order_without_rewriting_timestamps(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    service = RecallService(stub_graphiti_client, stub_memory_graph_adapter, ScoringService())
    stub_memory_graph_adapter.episode_embedding_results = _wire_rows()
    history = await service.recall_history("q")
    sources, note, _ = await _build_source_memories(
        service, "q", None, RetrievalTuningConfig(source_memory_spread=False),
        10, include_session=True,
    )
    assert note is None
    expected = ["invalid", "missing", "date-only", "old-offset", "same-a", "same-b", "late"]
    assert [m.uuid for m in history.memories] == expected
    assert [m.uuid for m in sources] == expected
    assert {m.uuid: m.reference_time for m in history.memories} == {u: t for u, _, t in _ROWS}
    assert {m.uuid: m.reference_time for m in sources} == {u: t for u, _, t in _ROWS}
    assert {m.uuid: m.rank for m in sources} == {u: i for i, (u, _, _) in enumerate(_ROWS, 1)}


def test_mixed_dimension_fallback_preserves_score_and_instant_order_across_pages():
    rows = _wire_rows()
    for i in range(254):
        rows.append({"uuid": f"padding-{i}", "content": "padding", "reference_time": "2026-07-22"})
    for i, row in enumerate(rows, 1):
        row["_row_id"] = i
        row["_embedding"] = [1.0, 0.0] if i <= 7 else [0.0, 1.0]
    # Eligible rows must survive page truncation and cosine has precedence over time.
    rows[0], rows[259] = rows[259], rows[0]
    for i, row in enumerate(rows, 1):
        row["_row_id"] = i

    def execute(_query, *, params):
        start = params["_after_id"]
        return [dict(row) for row in rows if row["_row_id"] > start][:params["_page_size"]]

    repository = EpisodeEmbeddingSearchMixin(SimpleNamespace(execute=execute))
    selected = repository._search_episode_embeddings_mixed_dim_native(
        where=["true"], evidence_lookup="", retired_label="false", include_retired=False,
        params={}, query_vector=[1.0, 0.0], limit=4,
    )
    assert [row["uuid"] for row in selected] == ["late", "same-a", "same-b", "old-offset"]


def test_temporal_fact_recency_cap_is_instant_based_and_keeps_the_undated_fallback():
    rows = [
        {"node_uuid": "entity", "fact": uuid, "created_at": stamp}
        for uuid, _, stamp in _ROWS
    ]
    # Absent, not malformed: F3 excludes unparseable bounds but keeps truly undated facts.
    rows.append({"node_uuid": "undated-only", "fact": "retained", "created_at": None})
    result = _build_temporal_facts(rows)
    assert [fact.fact for fact in result["entity"]] == ["late", "same-a", "same-b", "old-offset", "date-only"]
    assert result["entity"][1].created_at == "2026-07-21T06:00:01Z[UTC]"
    assert result["undated-only"][0].fact == "retained"


@pytest.mark.parametrize("scope", [None, "", NodeScope.SESSION])
def test_ranked_admission_applies_session_opt_in_and_owner(scope, stub_graphiti_client, stub_memory_graph_adapter):
    service = RecallService(stub_graphiti_client, stub_memory_graph_adapter, ScoringService())
    row = {"scope": scope, "session_id": "owner"}
    assert not _memory_admitted(service, row, include_session=False, session_id="owner", namespace=None)
    assert not _memory_admitted(service, row, include_session=True, session_id="other", namespace=None)
    assert _memory_admitted(service, row, include_session=True, session_id="owner", namespace=None)


@pytest.mark.asyncio
async def test_pending_enum_transitions_inject_ready_not_unknown_state(monkeypatch, stub_graphiti_client):
    pending = [
        {"uuid": "wait", "scope": NodeScope.PERSISTENT, "processing_state": ProcessingState.PENDING},
        {"uuid": "unknown", "scope": NodeScope.PERSISTENT, "processing_state": "NEW_UNRECOGNIZED_STATE"},
    ]
    graph = SimpleNamespace(
        fetch_relevant_pending_episodes=lambda *_a, **_kw: pending,
        fetch_episode_processing=lambda uuid: next(row for row in pending if row["uuid"] == uuid),
        fetch_linked_entity_uuids_for_episodes=lambda _ids: {},
    )
    ingest = SimpleNamespace(wait_for_episode_processing=AsyncMock(return_value={
        **pending[0], "_episode_recall_visible": True,
        "processing_state": ProcessingState.READY, "linked_entity_uuids": ["ready-entity"],
    }))
    monkeypatch.setattr("menhir.services.recall_support_pending.record_mcp_event", lambda **_kw: None)
    service = RecallService(stub_graphiti_client, graph, ScoringService(), ingest_service=ingest)
    visible, entities = await service._wait_for_pending_episodes("q", 3, 1.0)
    assert visible == []
    assert entities == ["ready-entity"]
    assert ingest.wait_for_episode_processing.await_args.args == ("wait",)

@pytest.mark.asyncio
async def test_recall_rehydrates_compressed_enum_freshness(
    monkeypatch, stub_graphiti_client, stub_memory_graph_adapter,
):
    from tests.test_recall_service import _setup_search_and_metadata

    service = RecallService(
        stub_graphiti_client, stub_memory_graph_adapter, ScoringService(), lifecycle_service=object(),
    )
    _setup_search_and_metadata(
        stub_graphiti_client, stub_memory_graph_adapter, freshness=FreshnessState.COMPRESSED,
    )
    scheduled = []
    monkeypatch.setattr(service, "_schedule_rehydration", scheduled.append)
    await service.recall("test query")
    assert scheduled == ["entity-1", "entity-2"]
