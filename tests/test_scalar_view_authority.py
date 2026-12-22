"""Current-state-only View authority gate (Step 7 canary) -- pure, offline.

Each gate is exercised in isolation: the happy path SUPPRESSES, and flipping exactly one
precondition drops the outcome back to ADVISORY at the expected gate. History / previous /
comparison / ambiguous intents are ADVISORY even when every other precondition holds.
"""

from __future__ import annotations

import pytest

from menhir.domain.scalar_view_authority import (
    AuthorityOutcome,
    AuthorityQuery,
    OverlappingFact,
    QueryIntent,
    ViewCandidate,
    decide_view_authority,
)

VIEW_AT = "2026-07-20T15:00:00-05:00"
FACT_AT = "2026-07-01T00:00:00-05:00"   # strictly older than the view


def _query(**over):
    base = dict(intent=QueryIntent.CURRENT_STATE, subject_uuid="ent-1")
    base.update(over)
    return AuthorityQuery(**base)


def _view(**over):
    base = dict(
        subject_uuid="ent-1", attribute="owned", scope="", value_kind="count", unit="",
        value=37, evidence_tier="agent", view_current=True, is_sole_current=True,
        valid_at=VIEW_AT,
    )
    base.update(over)
    return ViewCandidate(**base)


def _fact(**over):
    base = dict(subject_uuid="ent-1", attribute="owned", scope="", value=20, valid_at=FACT_AT)
    base.update(over)
    return OverlappingFact(**base)


def test_happy_path_suppresses():
    d = decide_view_authority(_query(), _view(), _fact())
    assert d.outcome is AuthorityOutcome.SUPPRESS and d.gate == "pass" and d.suppress


# ------------------------------------------------------------------ gate 1: query intent
@pytest.mark.parametrize("intent", [
    QueryIntent.HISTORY, QueryIntent.PREVIOUS_VALUE, QueryIntent.COMPARISON, QueryIntent.AMBIGUOUS,
])
def test_non_current_intent_is_advisory(intent):
    d = decide_view_authority(_query(intent=intent), _view(), _fact())
    assert d.outcome is AuthorityOutcome.ADVISORY and d.gate == "query_intent" and not d.suppress


# ------------------------------------------------------------------ gate 2: subject
def test_unresolved_query_subject_is_advisory():
    d = decide_view_authority(_query(subject_uuid=None), _view(), _fact())
    assert d.gate == "subject" and not d.suppress


def test_subject_mismatch_view_vs_fact_is_advisory():
    d = decide_view_authority(_query(), _view(subject_uuid="ent-1"), _fact(subject_uuid="ent-2"))
    assert d.gate == "subject" and not d.suppress


def test_subject_mismatch_query_vs_view_is_advisory():
    d = decide_view_authority(_query(subject_uuid="ent-9"), _view(), _fact())
    assert d.gate == "subject" and not d.suppress


# ------------------------------------------------------------------ gate 3: slot
def test_different_attribute_is_advisory():
    d = decide_view_authority(_query(), _view(), _fact(attribute="needed"))
    assert d.gate == "slot" and not d.suppress


def test_different_scope_is_advisory():
    d = decide_view_authority(_query(), _view(scope="work"), _fact(scope="home"))
    assert d.gate == "slot" and not d.suppress


def test_incomplete_view_slot_is_advisory():
    d = decide_view_authority(_query(), _view(attribute=""), _fact(attribute=""))
    assert d.gate == "slot" and not d.suppress


# ------------------------------------------------------------------ gate 4: evidence
@pytest.mark.parametrize("tier", [None, "", "model", "guess"])
def test_ungrounded_tier_is_advisory(tier):
    d = decide_view_authority(_query(), _view(evidence_tier=tier), _fact())
    assert d.gate == "evidence" and not d.suppress


@pytest.mark.parametrize("tier", ["agent", "trusted_tool", "manual", "user"])
def test_all_grounded_tiers_suppress(tier):
    d = decide_view_authority(_query(), _view(evidence_tier=tier), _fact())
    assert d.outcome is AuthorityOutcome.SUPPRESS


# ------------------------------------------------------------------ gate 5: uniqueness
def test_not_current_view_is_advisory():
    d = decide_view_authority(_query(), _view(view_current=False), _fact())
    assert d.gate == "uniqueness" and not d.suppress


def test_not_sole_current_is_advisory():
    d = decide_view_authority(_query(), _view(is_sole_current=False), _fact())
    assert d.gate == "uniqueness" and not d.suppress


# ------------------------------------------------------------------ gate 6: overlap
def test_same_value_is_advisory():
    d = decide_view_authority(_query(), _view(value=37), _fact(value=37))
    assert d.gate == "overlap" and not d.suppress


def test_fact_missing_valid_at_is_advisory():
    d = decide_view_authority(_query(), _view(), _fact(valid_at=None))
    assert d.gate == "overlap" and not d.suppress


def test_view_missing_valid_at_is_advisory():
    d = decide_view_authority(_query(), _view(valid_at=None), _fact())
    assert d.gate == "overlap" and not d.suppress


def test_fact_newer_than_view_is_advisory():
    d = decide_view_authority(_query(), _view(valid_at=FACT_AT), _fact(valid_at=VIEW_AT))
    assert d.gate == "overlap" and not d.suppress


def test_fact_equal_time_is_advisory():
    d = decide_view_authority(_query(), _view(valid_at=VIEW_AT), _fact(valid_at=VIEW_AT))
    assert d.gate == "overlap" and not d.suppress


def test_value_compared_by_normalized_string():
    # 37 (int) vs "37" (str) are the same value -> nothing to suppress.
    d = decide_view_authority(_query(), _view(value=37), _fact(value="37"))
    assert d.gate == "overlap" and not d.suppress


def test_neo4j_zoned_timestamp_form_is_parsed():
    # Neo4j toString(valid_at) yields "...Z[UTC]"; the gate must parse it (else gate 6 fails wrongly).
    d = decide_view_authority(
        _query(),
        _view(valid_at="2026-07-21T14:31:30.331Z[UTC]"),
        _fact(valid_at="2026-07-21T14:31:26.850Z[UTC]"),
    )
    assert d.outcome is AuthorityOutcome.SUPPRESS and d.gate == "pass"


@pytest.mark.unit
@pytest.mark.parametrize("bad_intent", [None, "current_state"])
def test_decide_view_authority_never_raises_on_none_or_invalid_intent(bad_intent) -> None:
    d = decide_view_authority(
        AuthorityQuery(intent=bad_intent, subject_uuid="s1"),  # type: ignore[arg-type]
        _view(),
        _fact(),
    )
    assert d.outcome is AuthorityOutcome.ADVISORY
    assert d.gate == "query_intent"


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
