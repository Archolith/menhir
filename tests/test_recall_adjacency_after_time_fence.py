"""Offline tests: a memory removed by recall's time check does not affect its neighbours' ranking."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from menhir.domain.recall import QueryPreset
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from tests.test_scalar_history_recall import _build_svc, _setup_search_and_metadata

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

QUERY = "what was the deploy port as of 2026-01-15"
BELIEF_QUERY = "what did we believe about the deploy port as of 2026-01-15"
EARLIER, LATER = "2025-06-01T00:00:00Z", "2026-06-01T00:00:00Z"
NOTE = "Graph adjacency unavailable"


def _edge(source: str, target: str, weight: float) -> dict[str, Any]:
    return {"source": source, "target": target, "weight": weight, "edge_uuid": f"{source}-{target}"}


def _setup(client: Any, adapter: Any, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Three memories; the strongest link joins entity-2 to entity-3. Returns the adjacency reads."""
    _setup_search_and_metadata(client, adapter)
    client.search_scored_results.append(("entity-3", "Third Entity", 0.6))
    adapter.candidate_metadata.append({
        "uuid": "entity-3", "name": "Third Entity", "scope": "PERSISTENT", "type": "SEMANTIC",
        "content": "third content", "summary": None, "last_accessed": datetime.now(timezone.utc),
        "edge_count": 1, "freshness": "ACTIVE", "user_flagged": False,
    })
    edges = [_edge("entity-1", "entity-2", 1.0), _edge("entity-2", "entity-3", 5.0)]
    reads: list[list[str]] = []

    def fetch(uuids: list[str], namespace: str | None = None) -> list[dict[str, Any]]:
        reads.append(list(uuids))
        return [e for e in edges if e["source"] in uuids and e["target"] in uuids]

    monkeypatch.setattr(adapter, "fetch_adjacency_pairs", fetch)
    return reads


def _provenance(uuid: str, valid_at: str) -> dict[str, Any]:
    return {
        "uuid": uuid, "evidence_node_kinds": [], "anchor_projects": [], "anchor_paths": [],
        "episode_sources": ["agent"], "work_artifacts": [],
        "fact_temporal": {"total": 1, "active": 1, "expired": 0, "valid_ats": [valid_at], "invalid_ats": []},
    }


async def _bonuses(client: Any, adapter: Any, query: str = QUERY, **recall_args: Any) -> dict[str, float]:
    result = await _build_svc(client, adapter).recall(query, preset=QueryPreset.KNOWLEDGE, **recall_args)
    return {row.uuid: row.breakdown.adjacency_bonus for row in result.results}


async def test_kept_neighbour_still_sets_the_maximum(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch)
    assert await _bonuses(stub_graphiti_client, stub_memory_graph_adapter) == pytest.approx(
        {"entity-1": 1 / 6, "entity-2": 1.0, "entity-3": 5 / 6})


@pytest.mark.parametrize("dated_by", ["node", "facts"])
async def test_removed_neighbour_adds_no_weight_and_does_not_set_the_maximum(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, dated_by,
) -> None:
    reads = _setup(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch)
    args: dict[str, Any] = {}
    if dated_by == "node":
        stub_memory_graph_adapter.candidate_metadata[2]["valid_at"] = LATER
    else:  # the start comes from the memory's facts, which are loaded late in the recall
        stub_memory_graph_adapter.candidate_provenance_rows = [_provenance("entity-3", LATER)]
        args["tuning"] = RetrievalTuningConfig(enable_warden_gate=True)
    assert await _bonuses(stub_graphiti_client, stub_memory_graph_adapter, **args) == pytest.approx(
        {"entity-1": 1.0, "entity-2": 1.0})
    assert [sorted(read) for read in reads] == [["entity-1", "entity-2"]]


@pytest.mark.parametrize(("query", "stamps"), [
    pytest.param(BELIEF_QUERY, {"created_at": LATER}, id="not-yet-known"),
    pytest.param(QUERY, {"invalid_at": EARLIER}, id="already-over"),
    pytest.param(QUERY, {"invalid_at": "someday"}, id="unreadable-date"),
])
async def test_every_reason_for_removal_leaves_the_neighbours_alone(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, query, stamps,
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch)
    stub_memory_graph_adapter.candidate_metadata[2].update(stamps)
    assert await _bonuses(stub_graphiti_client, stub_memory_graph_adapter, query) == pytest.approx(
        {"entity-1": 1.0, "entity-2": 1.0})


async def test_nothing_left_after_the_time_check_reads_no_adjacency(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
) -> None:
    reads = _setup(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch)
    for row in stub_memory_graph_adapter.candidate_metadata:
        row["valid_at"] = LATER
    assert await _bonuses(stub_graphiti_client, stub_memory_graph_adapter) == {}
    assert reads == []


async def test_failed_read_keeps_the_note_and_the_results(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
) -> None:
    _setup(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch)
    stub_memory_graph_adapter.candidate_metadata[2]["valid_at"] = LATER

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("adjacency unavailable")

    monkeypatch.setattr(stub_memory_graph_adapter, "fetch_adjacency_pairs", fail)
    result = await _build_svc(stub_graphiti_client, stub_memory_graph_adapter).recall(QUERY)
    assert {row.uuid for row in result.results} == {"entity-1", "entity-2"}
    assert (result.note or "").count(NOTE) == 1
