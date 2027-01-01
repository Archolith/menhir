"""The history list is shown on questions about a named past period, not only on "before" ones.

The current value is advisory on these questions (#1945), so without the list the answer held
only today's number. A current View exists in every test unless the test says otherwise.
"""

from __future__ import annotations

import pytest

from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from tests.test_scalar_history_recall import (
    _build_svc,
    _postcard_history_view,
    _setup_observation_lane,
    _setup_search_and_metadata,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PAST = [
    "what was my postcard count last year",
    "is my postcard count higher than last year",
    "how has my postcard count changed over time",
    "was my postcard count lower last month",
]
PRESENT = [
    "how many postcards do I have",
    "how many postcards do I have now",
    "what is the count of postcards I own from my trip last year",
]


def _state_view(**extra) -> dict:
    return {
        "uuid": "sv-1", "value": 37, "name": "postcards: 37",
        "view_key": "vk-1", "attribute": "postcard_count",
        "subject_uuid": "ent-postcards", "namespace": "proj",
        "valid_at": "2026-07-01T00:00:00+00:00",
        "recall_eligible": True, **extra,
    }


async def _recall(client, adapter, query, *, history=None, state=None, authority=True,
                  tuning=None, **kwargs):
    _setup_search_and_metadata(client, adapter)
    _setup_observation_lane(
        adapter, history_view=history or _postcard_history_view(), state_view=state or _state_view())
    svc = _build_svc(client, adapter, scalar_view_authority_enabled=authority,
                     scalar_history_enabled=True, **kwargs)
    return await svc.recall(query, namespace="proj", tuning=tuning)


def _history(res):
    rows = [r for r in res.results if r.view_kind == "scalar_history"]
    verdicts = [v for v in (res.authority_layer or ()) if v.kind == "history"]
    return rows, verdicts


@pytest.mark.parametrize("authority", [True, False])
@pytest.mark.parametrize("query", PAST)
async def test_past_period_question_shows_earlier_values(
    stub_graphiti_client, stub_memory_graph_adapter, query, authority,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, query, authority=authority)
    [row], [verdict] = _history(res)
    assert row.is_scalar_authority is False
    assert verdict.status == "advisory" and verdict.value is None
    assert [c.value for c in verdict.contributors] == [17, 25]


@pytest.mark.parametrize("query", PAST)
async def test_current_value_is_still_shown_beside_the_list(
    stub_graphiti_client, stub_memory_graph_adapter, query,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, query)
    [current] = [v for v in res.authority_layer if v.kind == "current"]
    assert current.status == "advisory" and current.value == 37


@pytest.mark.parametrize("authority", [True, False])
@pytest.mark.parametrize("query", PRESENT)
async def test_question_about_the_present_is_unchanged(
    stub_graphiti_client, stub_memory_graph_adapter, query, authority,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, query, authority=authority)
    assert _history(res) == ([], [])


async def test_a_value_that_never_changed_gives_no_list(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    history = _postcard_history_view()
    history["entries"] = [{**history["entries"][0], "operation": "absolute"}]
    history.update(entry_count=1, operation_counts={"absolute": 1})
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, PAST[0], history=history)
    assert _history(res) == ([], [])


async def test_a_loosely_related_slot_gives_no_list(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, PAST[0],
                        tuning=RetrievalTuningConfig(scalar_verdict_min_similarity=0.99))
    assert _history(res) == ([], [])


@pytest.mark.parametrize(("subject", "shown"), [("ent-postcards", True), ("ent-someone-else", False)])
async def test_only_the_asked_about_subject_gives_a_list(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, subject, shown,
):
    monkeypatch.setattr("menhir.services.replaced_value_match.resolve_query_subjects",
                        lambda *args, **kwargs: {subject})
    rows, _ = _history(await _recall(stub_graphiti_client, stub_memory_graph_adapter, PAST[0]))
    assert bool(rows) is shown


async def test_a_counted_slot_still_gives_no_list(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, PAST[0],
                        state=_state_view(scalar_basis="counted"), counting_enabled=True)
    assert _history(res) == ([], [])
