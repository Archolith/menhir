"""Offline tests: recall keeps a fact current until a replacement that starts later takes over."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from menhir.domain.temporal import RecallTemporalContext, derive_edge_temporal_projection
from menhir.mcp.formatters_memory import _format_when
from menhir.services.recall_policies import (
    _build_temporal_facts,
    label_and_collapse_self_tiers,
    replaced_fact_texts,
)
from menhir.services.recall_support_adjacency import _current_adjacency_rows
from tests.test_inferred_self_recall import ANCHORED, INFERRED, _sm

LEARNED = "2026-12-30T00:00:00+00:00"
START = "2025-01-01T00:00:00+00:00"
MOVE = "2027-03-01T00:00:00+00:00"
BEFORE = datetime(2026, 12, 31, tzinfo=timezone.utc)
MOVE_DAY = datetime(2027, 3, 1, tzinfo=timezone.utc)


def paris(**over: Any) -> dict[str, Any]:
    """Paris as Graphiti stores it once Rome is known: withdrawn at once, ended at the move."""
    return {
        "node_uuid": "me", "fact": "lives in Paris", "valid_at": START, "invalid_at": MOVE,
        "created_at": START, "expired_at": LEARNED, "ended_by_reason": "newer_candidate",
    } | over


def rome() -> dict[str, Any]:
    return {
        "node_uuid": "me", "fact": "lives in Rome", "valid_at": MOVE, "invalid_at": None,
        "created_at": LEARNED, "expired_at": None,
    }


def at(now: datetime, as_of: str | None = None, **kwargs: Any) -> RecallTemporalContext:
    return RecallTemporalContext.capture(as_of, now=now, **kwargs)


def roles(rows: list[dict[str, Any]], temporal: RecallTemporalContext) -> dict[str, str]:
    facts = _build_temporal_facts(rows, temporal=temporal, replaced_last=True)["me"]
    return {str(fact.fact): fact.temporal_role for fact in facts}


# A missing reason is what FalkorDB and older facts have.
@pytest.mark.parametrize("reason", ["newer_candidate", "contradiction", None])
def test_old_fact_is_current_until_the_change(reason: str | None) -> None:
    rows = [rome(), paris(ended_by_reason=reason)]
    assert roles(rows, at(BEFORE)) == {
        "lives in Paris": "current_belief", "lives in Rome": "future"}
    assert roles(rows, at(MOVE_DAY)) == {
        "lives in Paris": "superseded_belief", "lives in Rome": "current_belief"}


def test_old_fact_is_not_listed_as_replaced_text_before_the_change() -> None:
    rows = [rome(), paris()]
    assert replaced_fact_texts(rows, temporal=at(BEFORE)) == {"me": set()}
    assert replaced_fact_texts(rows, temporal=at(MOVE_DAY)) == {"me": {"lives in Paris"}}


@pytest.mark.parametrize("over", [
    {"invalid_at": LEARNED},                      # already changed
    {"invalid_at": None},                         # no date for the change
    {"invalid_at": "someday"},                    # unreadable date
    {"valid_at": MOVE},                           # never held: starts when it ends
    {"valid_at": None},                           # unknown start: the end may not be the change
    {"ended_by_reason": "own_end"},               # not replaced
])
def test_other_withdrawn_facts_do_not_become_current(over: dict[str, Any]) -> None:
    assert roles([paris(**over), rome()], at(BEFORE)).get("lives in Paris") != "current_belief"


def test_dated_questions_use_the_date_asked_about() -> None:
    rows = [rome(), paris()]
    for as_of in ("2026-01-01", "2027-02-01"):
        assert roles(rows, at(BEFORE, as_of, world_only=True)) == {"lives in Paris": "current_belief"}
    assert roles(rows, at(BEFORE, "2027-04-01", world_only=True))["lives in Paris"] == "superseded_belief"
    # A question about knowledge before the replacement was learned already kept it.
    assert roles(rows, at(BEFORE, "2026-06-01", knowledge_only=True)) == {
        "lives in Paris": "current_belief"}


def test_link_of_the_old_fact_still_shapes_ranking_until_the_change() -> None:
    row = paris() | {"source": "me", "target": "paris", "weight": 1.0, "edge_uuid": "e1"}
    assert len(_current_adjacency_rows([row], at(BEFORE))[0]) == 1
    assert _current_adjacency_rows([row], at(MOVE_DAY))[0] == []


def fact_temporal(*, active: list[tuple[str | None, str | None]], expired: int,
                  held: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "total": len(active) + expired, "active": len(active), "expired": expired,
        "valid_ats": [s for s, _ in active if s], "invalid_ats": [e for _, e in active if e],
        "ends_later": [{"valid_at": s, "invalid_at": e} for s, e in held],
    }


def test_memory_with_an_old_and_a_later_fact_is_not_future() -> None:
    row = fact_temporal(active=[(MOVE, None)], expired=1, held=[(START, MOVE)])
    assert derive_edge_temporal_projection(row, context=at(BEFORE)) == {"valid_at": START}
    assert derive_edge_temporal_projection(row, context=at(MOVE_DAY)) == {"valid_at": MOVE}


def test_memory_whose_only_fact_ends_later_is_not_expired() -> None:
    row = fact_temporal(active=[], expired=1, held=[(START, MOVE)])
    assert derive_edge_temporal_projection(row, context=at(BEFORE)) == {
        "valid_at": START, "invalid_at": MOVE}
    assert derive_edge_temporal_projection(row, context=at(MOVE_DAY)) == {"all_facts_expired": True}


def test_other_expired_facts_of_the_memory_are_not_counted() -> None:
    row = fact_temporal(active=[], expired=3, held=[(START, MOVE)])
    assert derive_edge_temporal_projection(row, context=at(BEFORE)) == {
        "valid_at": START, "invalid_at": MOVE}


def test_question_about_the_past_reads_every_fact_when_one_still_holds() -> None:
    row = fact_temporal(active=[], expired=2, held=[(START, MOVE)]) | {
        "all_valid_ats": ["2020-01-01T00:00:00+00:00", START], "all_invalid_ats": [START, MOVE]}
    assert derive_edge_temporal_projection(
        row, include_replaced=True, context=at(BEFORE, "2019-01-01", world_only=True),
    ) == {"valid_at": "2020-01-01T00:00:00+00:00", "invalid_at": MOVE}


@pytest.mark.parametrize("old_first", [True, False])
def test_old_and_later_self_facts_that_read_alike_are_both_kept(old_first: bool) -> None:
    text = "The user rents the apartment on Main Street from Dana for the whole year"
    old = _build_temporal_facts([paris(fact=text)], temporal=at(BEFORE))["me"]
    new = _build_temporal_facts([rome() | {"fact": text}], temporal=at(BEFORE))["me"]
    anchored, inferred = (old, new) if old_first else (new, old)
    out = label_and_collapse_self_tiers(
        [_sm(ANCHORED, anchored), _sm(INFERRED, inferred)], anchored_uuid=ANCHORED, inferred_uuid=INFERRED)
    assert sorted(f.temporal_role for sm in out for f in sm.temporal_facts) == ["current_belief", "future"]


def test_reply_for_a_later_fact_that_is_already_replaced() -> None:
    milan_next = rome() | {"invalid_at": "2027-06-01T00:00:00+00:00", "expired_at": LEARNED}
    fact = _build_temporal_facts([milan_next], temporal=at(BEFORE))["me"][0]
    assert fact.temporal_role == "future"
    assert "replacement learned" in _format_when(fact)


def test_reply_says_the_replacement_is_known_not_that_the_fact_is_superseded() -> None:
    before = _build_temporal_facts([paris()], temporal=at(BEFORE))["me"][0]
    assert _format_when(before).endswith(f"learned {START}, replacement learned {LEARNED}")
    after = _build_temporal_facts([paris()], temporal=at(MOVE_DAY))["me"][0]
    assert _format_when(after).endswith(f"learned {START}, superseded {LEARNED}")
