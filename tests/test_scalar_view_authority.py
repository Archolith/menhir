"""How a question relates to a value over time (query intent), and the scalar View items route -- pure, offline.

The intent mapping is conservative: only an EXPLICIT current cue is CURRENT_STATE; a history cue is
PREVIOUS_VALUE, an as-of world-time query is COMPARISON, and a bare query is AMBIGUOUS.
"""

from __future__ import annotations

import pytest

from menhir.domain.scalar_view_authority import QueryIntent, authority_query_intent


# --------------------------------------------------------------- intent mapping
@pytest.mark.parametrize("q,expected", [
    ("How many coins do I own now?", QueryIntent.CURRENT_STATE),
    ("What is my current wake time?", QueryIntent.CURRENT_STATE),
    ("How many coins did I own, previously?", QueryIntent.PREVIOUS_VALUE),
    ("What did my day off used to be?", QueryIntent.PREVIOUS_VALUE),
    ("What did I own as of 2026-01-01?", QueryIntent.COMPARISON),
    ("How many coins do I own?", QueryIntent.AMBIGUOUS),   # no explicit cue -> advisory
    ("", QueryIntent.AMBIGUOUS),
])
def test_authority_query_intent(q, expected):
    assert authority_query_intent(q) == expected


@pytest.mark.unit
def test_fetch_scalar_view_items_derives_event_at_and_source_sentence_from_repository_rows() -> None:
    from types import SimpleNamespace

    from menhir.services.scalar_view_items import fetch_scalar_view_items

    # Realistic ScalarViewRepository.fetch_scalar_authority_contributors output:
    # carries turn_text + time_basis, NOT pre-populated event_at / source_sentence.
    adapter = SimpleNamespace(
        fetch_scalar_authority_contributors=lambda **_k: {
            "total": 2,
            "next_offset": None,
            "contributors": [
                {
                    "assertion_id": "a1",
                    "relation": "CONTRIBUTED_TO",
                    "operation": "occurrence",
                    "value": 1,
                    "stated_span": "viewed a 1-bedroom condo",
                    "valid_at": "2023-03-08T10:00:00+00:00",
                    "evidence_tier": "user",
                    "episode_uuid": "ep1",
                    "time_basis": "episode_reference",
                    "turn_text": (
                        "I am looking for a new place. I viewed a 1-bedroom condo on February 10th "
                        "and liked the neighborhood."
                    ),
                },
                {
                    "assertion_id": "a2",
                    "relation": "CONTRIBUTED_TO",
                    "operation": "set",
                    "value": 5,
                    "stated_span": "5 books",
                    "valid_at": "2026-01-11T00:00:00Z",
                    "evidence_tier": "user",
                    "episode_uuid": "ep2",
                    "time_basis": "episode_reference",
                    "turn_text": "I own 5 books.",
                },
            ],
        },
        list_scalar_history_entries=lambda **_k: {"total": 0, "entries": []},
    )
    out = fetch_scalar_view_items(adapter, view_uuid="v1", namespace="work")
    assert out["total"] == 2
    assert out["items"][0]["event_at"].startswith("2023-02-10")
    assert "on February 10th" in out["items"][0]["source_sentence"]
    assert "turn_text" not in out["items"][0]
    assert "event_at" not in out["items"][1]
    assert "source_sentence" not in out["items"][1]
    assert "turn_text" not in out["items"][1]


@pytest.mark.unit
def test_scalar_authority_contributors_route_enriches_occurrence_timing_and_strips_turn_text() -> None:
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api.routes import router

    adapter = SimpleNamespace(
        fetch_scalar_authority_contributors=lambda **_k: {
            "total": 1,
            "offset": 0,
            "limit": 8,
            "next_offset": None,
            "contributors": [
                {
                    "assertion_id": "a1",
                    "relation": "CONTRIBUTED_TO",
                    "operation": "occurrence",
                    "value": 1,
                    "stated_span": "viewed a 1-bedroom condo",
                    "valid_at": "2023-03-08T10:00:00+00:00",
                    "evidence_tier": "user",
                    "episode_uuid": "ep1",
                    "time_basis": "episode_reference",
                    "turn_text": (
                        "I viewed a 1-bedroom condo on February 10th and liked the neighborhood."
                    ),
                },
            ],
        },
    )
    app = FastAPI()
    app.state.runtime_ctx = SimpleNamespace(
        built=SimpleNamespace(graph_adapter=adapter),
        capabilities=None,
    )
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get(
            "/api/scalar-authority/v1/contributors", params={"namespace": "work"},
        )
    assert response.status_code == 200, response.text
    contributor = response.json()["contributors"][0]
    assert contributor["event_at"].startswith("2023-02-10")
    assert contributor["event_basis"] == "explicit"
    assert contributor["mentioned_at"] == "2023-03-08T10:00:00+00:00"
    assert "on February 10th" in contributor["source_sentence"]
    assert "turn_text" not in contributor
