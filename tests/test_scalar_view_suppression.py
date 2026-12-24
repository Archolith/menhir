"""Provenance-linked View suppression planner (Step 7b) -- pure, offline.

Covers the conservative intent mapping and the planner: only a provenance row whose source
episode is actually present as a candidate, on an explicit current-state query, with a gate PASS,
is suppressed. History/as-of/bare queries never suppress; a row not in the candidate set is ignored.
"""

from __future__ import annotations

from time import perf_counter

import pytest

from menhir.domain.scalar_view_authority import QueryIntent
from menhir.domain.scalar_view_suppression import (
    authority_query_intent,
    plan_view_suppression,
)

NOW = "2026-07-20T15:00:00-05:00"
OLD = "2026-07-01T00:00:00-05:00"


def _row(**over):
    base = dict(
        candidate_uuid="ep-stale", subject_uuid="self", attribute="owned", scope="",
        value_kind="count", unit="", view_value=37, view_valid_at=NOW, evidence_tier="agent",
        view_current=True, is_sole_current=True, stale_value=20, stale_valid_at=OLD,
        is_replaced_value_memory=True,
    )
    base.update(over)
    return base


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


@pytest.mark.parametrize("q", [
    "Is my day off now the same as it was in March?",            # both from #1252
    "Do I have a different day off now than I did last year?",
    "Do I own more coins now than last year?",
    "Do I own more coins now?",
    "Has my rent changed from what it is now?",
    "Is my current day off still Friday?",
    "How does my current rent compare to March?",
    "How does my current rent compare with my old one?",
    "What was I paying in rent last year versus now?",
    "What was my day off in March, and what is it now?",
    "What wasn\u2019t on my current plan?",
    "How many coins now, and how many two years ago?",
    "How many coins in 2024 and how many now?",
    "My day off now and my day off last March",
    "What is my day off, then and now?",
    "What are my previous rent and my current rent?",
    "List my old rent and my current rent",
    "Is my rent now higher than 2023?",           # a year or a span of time is an earlier value
    "Is my current weight lower than 30 days back?",
    "Has my rent gone up now?",
    "Have I gained weight now?",
    "What is my rent between March and today?",
    "What are my current rent and my March rent?",
    "What are my current rent and my first rent?",
    "Do I have as many coins now as a year back?",
    "Is my current rent higher than two quarters back?",
    "Is my current weight lower than 12 March?",
    "Have I lost weight now?",
    "Has my rent now doubled?",
    "Has my day off moved now?",
    "Has my weight gone from 80 to what it is now?",
    "What are my current and past addresses?",
    "What are my current rent and March's rent?",
    "Is my rent now as high as when I moved in?",
    "Is my rent now double what I paid in college?",
    "Is my schedule today like last Monday?",
])
def test_now_versus_then_keeps_the_older_fact(q):
    """A current cue does not make a comparison a current-state question (#1252)."""
    plan = plan_view_suppression(q, [_row()], {"ep-stale"})
    assert plan.intent is QueryIntent.AMBIGUOUS
    assert not plan.any_suppressed and plan.decisions[0].gate == "query_intent"


@pytest.mark.parametrize("q", [
    "How many coins do I own right now?",
    "What is my latest weight?",
    "Do I currently own a car?",
    "Do I currently own more than 20 coins?",     # measured against a number, not the past
    "Is my rent now higher than $900?",
    "Is my current rent higher than \u00a3900?",
    "Do I now own more than twenty coins?",
    "I was wondering what my current rent is",
    "What did I say my current rent is?",
    "Where does my younger brother live now?",
    "Where do I live now that I moved?",
    "What was my latest weight?",
    "What did you say my current rent is?",
    "Is my rent now more than 2000 dollars?",
    "Do I currently own more than 2000 coins?",
    "Do I currently have more than 10 days of vacation?",
    "Do I now have more than fifteen coins?",
    "What is my current day off, and what will it be next month?",
    "my current day off",
    "How old is my dog now?",
    "What may I spend on my current plan?",       # "may" is not a month here
    "Which sametime client do I use now?",        # whole words only
])
def test_plain_current_question_still_suppresses(q):
    plan = plan_view_suppression(q, [_row()], {"ep-stale"})
    assert plan.intent is QueryIntent.CURRENT_STATE
    assert plan.suppressed_uuids == frozenset({"ep-stale"})


@pytest.mark.parametrize("filler", [" ", "\t\n", "than ", "more than ", "last a "])
def test_intent_stays_fast_on_a_long_query(filler):
    """Recall puts no length limit on a query, and this runs on the event loop."""
    started = perf_counter()
    authority_query_intent("now more" + filler * 40_000 + "x")
    assert perf_counter() - started < 2.0


# --------------------------------------------------------------- planner: happy path
def test_current_query_suppresses_provenance_linked_candidate():
    plan = plan_view_suppression("How many coins do I own now?", [_row()], {"ep-stale", "ep-other"})
    assert plan.intent is QueryIntent.CURRENT_STATE
    assert plan.suppressed_uuids == frozenset({"ep-stale"}) and plan.any_suppressed
    assert plan.decisions[0].outcome == "suppress" and plan.decisions[0].gate == "pass"


def test_historical_query_suppresses_nothing():
    plan = plan_view_suppression("How many coins did I used to own?", [_row()], {"ep-stale"})
    assert plan.intent is QueryIntent.PREVIOUS_VALUE
    assert not plan.any_suppressed and plan.decisions[0].gate == "query_intent"


def test_bare_query_is_ambiguous_and_suppresses_nothing():
    plan = plan_view_suppression("How many coins do I own?", [_row()], {"ep-stale"})
    assert plan.intent is QueryIntent.AMBIGUOUS and not plan.any_suppressed


# --------------------------------------------------------------- planner: provenance gating
def test_row_not_in_candidate_set_is_ignored():
    plan = plan_view_suppression("What do I own now?", [_row(candidate_uuid="ep-absent")], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions == ()


def test_same_value_row_not_suppressed():
    plan = plan_view_suppression("What do I own now?", [_row(stale_value=37)], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "overlap"


def test_ungrounded_view_not_suppressed():
    plan = plan_view_suppression("What do I own now?", [_row(evidence_tier=None)], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "evidence"


def test_not_sole_current_not_suppressed():
    plan = plan_view_suppression("What do I own now?", [_row(is_sole_current=False)], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "uniqueness"


def test_multiple_rows_only_eligible_suppressed():
    rows = [
        _row(candidate_uuid="ep-a", attribute="owned", stale_value=20),           # suppress
        _row(candidate_uuid="ep-b", attribute="wake_time", value_kind="clock_time",
             view_value="07:30", stale_value="07:30"),                            # same value -> keep
        _row(candidate_uuid="ep-c", attribute="day_off", value_kind="weekday",
             view_value="Wednesday", stale_value="Monday"),                       # suppress
    ]
    plan = plan_view_suppression("What is true now?", rows, {"ep-a", "ep-b", "ep-c"})
    assert plan.suppressed_uuids == frozenset({"ep-a", "ep-c"})


# --------------------------------------------------------------- planner: the memory's own text (#568)
@pytest.mark.parametrize("mark", [False, None, "yes"])
def test_memory_that_does_not_hold_only_the_replaced_value_is_kept(mark):
    plan = plan_view_suppression(
        "What is true now?", [_row(is_replaced_value_memory=mark)], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "candidate"


def test_unmarked_row_is_kept():
    row = _row()
    del row["is_replaced_value_memory"]
    plan = plan_view_suppression("What is true now?", [row], {"ep-stale"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "candidate"


# --------------------------------------------------------------- planner: the question's subject (#1253)
def test_question_about_another_subject_keeps_the_memory():
    plan = plan_view_suppression(
        "How many cars do I own now?", [_row(subject_uuid="dad")], {"ep-stale"}, query_subjects={"self"})
    assert not plan.any_suppressed and plan.decisions[0].gate == "subject"


def test_question_about_the_rows_subject_still_suppresses():
    plan = plan_view_suppression(
        "How many cars do dad and I own now?", [_row(subject_uuid="dad")], {"ep-stale"},
        query_subjects={"self", "dad"})
    assert plan.suppressed_uuids == {"ep-stale"}
