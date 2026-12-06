"""Count-unavailable hint (#1110): pure detector and recall wiring. Offline."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from menhir.domain.count_anchor_hint import count_unavailable_hint
from menhir.domain.recall import RecallResult
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

ANCHORED = (
    "How many properties did I view before making an offer on the townhouse "
    "in the Brookside neighborhood?"
)
COUNT_QUERY = "How many times has the deploy failed?"


# --------------------------------------------------------------------------- detector

@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "How many times has the deploy failed?",
    "how often do deploys fail",
    "number of times we rolled back",
    "How many deploys failed?",
])
def test_count_question_without_counted_total_yields_note(query) -> None:
    # Fails if the count-question gate misses a phrasing or the note text changes.
    hint = count_unavailable_hint(query, has_counted_total=False)
    assert hint is not None
    assert hint.startswith("No counted total was found for this question.")


@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "How many times has the deploy failed?",
    "how often do deploys fail",
    "number of times we rolled back",
    "How many deploys failed?",
])
def test_count_question_with_counted_total_yields_no_note(query) -> None:
    # Fails if the note is emitted even when a counted total exists.
    assert count_unavailable_hint(query, has_counted_total=True) is None


@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "what database do we use",
    "why did the deploy fail",
    "",
    None,
])
def test_non_count_queries_yield_no_note(query) -> None:
    # Fails if the detector fires on non-count or empty queries.
    assert count_unavailable_hint(query, has_counted_total=False) is None


# --------------------------------------------------------------------------- recall pipeline

def _setup_search_and_metadata(client, adapter) -> None:
    """Baseline search results and metadata: the standard two-entity pool."""
    client.search_scored_results = [
        ("entity-1", "Test Entity", 0.85),
        ("entity-2", "Another Entity", 0.65),
    ]
    adapter.candidate_metadata = [
        {
            "uuid": "entity-1", "name": "Test Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "test content", "summary": None,
            "last_accessed": datetime.now(timezone.utc), "edge_count": 5,
            "freshness": "ACTIVE", "user_flagged": False,
        },
        {
            "uuid": "entity-2", "name": "Another Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "other content", "summary": None,
            "last_accessed": datetime.now(timezone.utc), "edge_count": 3,
            "freshness": "ACTIVE", "user_flagged": False,
        },
    ]


async def _recall(client, adapter, query, **svc_kw) -> RecallResult:
    _setup_search_and_metadata(client, adapter)
    for row in adapter.candidate_metadata:  # in-namespace, so candidates survive
        row["namespace"] = "proj"
    svc = RecallService(
        graphiti_client=client, graph_adapter=adapter, scoring_service=ScoringService(), **svc_kw)
    return await svc.recall(query, namespace="proj")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_counting_enabled_count_question_without_counted_view_gets_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if recall stops setting the note when counting is on but no counted View exists.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, COUNT_QUERY,
                        counting_enabled=True)
    assert res.query_hint is not None
    assert "No counted total was found" in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_counting_disabled_count_question_has_no_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the note is emitted when counting is off (no counted total is expected then).
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, COUNT_QUERY,
                        counting_enabled=False)
    assert res.query_hint is None or "No counted total" not in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_anchored_count_question_gets_both_hints(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the two hints are not space-joined, or one replaces the other.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, ANCHORED,
                        counting_enabled=True)
    assert res.query_hint is not None
    assert "This count is anchored on" in res.query_hint
    assert "No counted total was found" in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_non_count_query_with_counting_enabled_has_no_hint(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if a hint is emitted for a query that asks for no count.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter,
                        "what database do we use", counting_enabled=True)
    assert res.query_hint is None
