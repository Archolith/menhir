"""A history question never lets the current scalar View lead (#170).

"How many coins did I have before?" is not answered by the current value. The current View is
still shown, but as advisory, so an agent reading the verdict does not take today's number as
the answer to a question about the past. Current-state and bare questions keep leading.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.domain.scalar_view_authority import QueryIntent
from menhir.domain.scalar_view_suppression import authority_query_intent
from menhir.domain.self_identity import self_uuid_for_namespace
from tests.test_recall_service import (
    _build_recall_service,
    _one_observation_hit,
    _setup_search_and_metadata,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

VIEW_NAME = "user's owned: 37. current owned = 37."


def _wire(client, adapter):
    _setup_search_and_metadata(client, adapter)
    adapter.search_assertion_embeddings = lambda vec, *, limit, namespaces: _one_observation_hit()
    adapter.fetch_current_scalar_view_for_slot = (
        lambda *, subject_uuid, attribute, scope, value_kind, unit, namespace: {
            "uuid": "view-owned-current", "value": 37, "name": VIEW_NAME, "view_key": "vk-owned",
            "attribute": "owned", "subject_uuid": subject_uuid, "namespace": "proj",
            "valid_at": "2026-07-02T00:00:00+00:00", "recall_eligible": True,
        })
    # A foundation tier, so the View would lead on a current-state question.
    adapter.scalar_state_service = lambda: SimpleNamespace(
        current_authority=lambda subj, *, namespace, as_of: {("owned", "", "count", ""): "user"})


async def _current(client, adapter, query):
    _wire(client, adapter)
    svc = _build_recall_service(client, adapter, scalar_view_authority_enabled=True)
    res = await svc.recall(query, namespace="proj")
    verdicts = [v for v in res.authority_layer or [] if v.kind == "current"]
    assert len(verdicts) == 1, "the current View must still be shown"
    item = {r.name: r for r in res.results}[VIEW_NAME]
    return verdicts[0], item


@pytest.mark.parametrize("query", [
    "how many rare coins did I have before",
    "how many rare coins did I used to have",
])
async def test_history_question_keeps_current_view_advisory(
    stub_graphiti_client, stub_memory_graph_adapter, query,
):
    assert authority_query_intent(query) is QueryIntent.PREVIOUS_VALUE
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == "advisory"
    assert verdict.value == 37 and verdict.has_foundation is True
    assert item.is_scalar_authority is False


@pytest.mark.parametrize(("query", "intent"), [
    ("how many rare coins now", QueryIntent.CURRENT_STATE),
    ("how many rare coins do I have", QueryIntent.AMBIGUOUS),
])
async def test_current_and_bare_questions_still_lead(
    stub_graphiti_client, stub_memory_graph_adapter, query, intent,
):
    assert authority_query_intent(query) is intent
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == "leads"
    assert item.is_scalar_authority is True


@pytest.mark.parametrize(("query", "kept"), [
    ("Do I have more rare coins now than I did last year?", True),   # #1252
    ("Is my rare coin count now the same as it was in March?", True),
    ("how many rare coins do I have now", False),
])
async def test_comparison_keeps_the_older_fact_beside_the_current_view(
    stub_graphiti_client, stub_memory_graph_adapter, query, kept,
):
    """End to end: the comparison returns both values; a plain current question drops the old one."""
    adapter = stub_memory_graph_adapter
    _wire(stub_graphiti_client, adapter)
    for meta in adapter.candidate_metadata:
        meta["namespace"] = "proj"  # or the namespace filter drops them before suppression runs
    # Only a memory that says nothing but the replaced value can be dropped (#568).
    old = "User owned 20 rare coins"
    adapter.candidate_metadata[0].update(name=old, content=old)
    stub_graphiti_client.search_scored_results[0] = ("entity-1", old, 0.85)
    row = {
        "candidate_uuid": "entity-1", "subject_uuid": self_uuid_for_namespace("proj"),
        "attribute": "owned", "scope": "",
        "value_kind": "count", "unit": "", "view_value": 37, "evidence_tier": "user",
        "view_valid_at": "2026-07-02T00:00:00+00:00", "view_current": True, "is_sole_current": True,
        "stale_value": 20, "stale_span": "I own 20 rare coins", "stale_valid_at": "2026-03-01T00:00:00+00:00",
    }
    adapter.backend = SimpleNamespace(suppressible_provenance=lambda *, namespace, candidate_uuids: [row])
    svc = _build_recall_service(stub_graphiti_client, adapter, scalar_view_authority_enabled=True)

    res = await svc.recall(query, namespace="proj")

    names = {r.name for r in res.results}
    assert VIEW_NAME in names, "the current value is half of the answer"
    assert "Another Entity" in names, "a fact outside the suppressed slot is never touched"
    assert (old in names) is kept
    # The current View keeps the standing it had: only the drop of the older fact is withheld.
    assert [v.status for v in res.authority_layer or [] if v.kind == "current"] == ["leads"]
