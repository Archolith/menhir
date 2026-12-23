"""Suppression drops only a memory of the replaced value the question is about (#568, #1253)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services.recall_support_frontier import RecallFrontierMixin
from menhir.services.replaced_value_match import mark_replaced_value_rows, resolve_query_subjects

NS = "team"
ME = self_uuid_for_namespace(NS)
OLD, NEW = "2026-07-01T00:00:00Z", "2026-07-20T00:00:00Z"


def _row(kind="measurement", old=82, new=78, *, attribute="weight", unit="kg", span="I weigh 82 kg", **over):
    return {
        "candidate_uuid": "m", "subject_uuid": ME, "subject_display": "user", "attribute": attribute,
        "scope": "", "value_kind": kind, "unit": unit, "view_value": json.dumps(new),
        "stale_value": json.dumps(old), "stale_span": span, "evidence_tier": "user", "view_current": True,
        "is_sole_current": True, "view_valid_at": NEW, "stale_valid_at": OLD, **over,
    }


CATS = _row("count", 3, 4, attribute="cats_owned", unit="", span="I have 3 cats")
WORK = _row("status", "Acme", "Globex", attribute="employer", unit="", span="I work at Acme")

VEGETARIAN = _row("boolean", True, False, attribute="is_vegetarian", unit="", span="I am vegetarian")
RUN = _row("frequency", 3, 5, attribute="run_frequency", unit="per week", span="I run 3 times a week")


def _is_memory_of(query, text, row):
    return mark_replaced_value_rows(query, [row], {"m": text})[0]["is_replaced_value_memory"]


@pytest.mark.parametrize("query,text,row", [
    ("What is my weight now?", "user weighs 82 kg", _row()),
    ("What is my weight now?", "The user's weight is 82kg.", _row()),
    ("How many cats do I have now?", "user has three cats", CATS),
    ("Where do I work now?", "user works at Acme", WORK),
    ("When do I wake up now?", "user wakes at 7:30 am",
     _row("clock_time", "07:30", "06:00", attribute="wake_time", unit="", span="I wake up at 7:30")),
    ("When is my class today?", "The class starts at 7:30 pm",
     _row("clock_time", "19:30", "18:00", attribute="class_start", unit="", span="class starts at 19:30")),
    ("What is my day off now?", "user has Mondays off",
     _row("weekday", "Monday", "Friday", attribute="day_off", unit="", span="my day off is Monday")),
    ("How long is my commute now?", "The user's commute takes 1 hour and 30 minutes",
     _row("duration", 5400, 2400, attribute="commute", unit="seconds", span="commute takes 90 minutes")),
    ("How often do I run now?", "user runs 3 times a week", RUN),
    ("Am I vegetarian now?", "user is vegetarian", VEGETARIAN),
    ("What is my role now?", "user is a senior engineer",
     _row("status", "senior engineer", "engineer", attribute="role", unit="", span="I am a senior engineer")),
    ("What is my league record today?", "The user's league record is 3-2",
     _row("status", "3-2", "5-2", attribute="league_record", unit="", span="our record is 3-2")),
    # Other things in the memory do not matter when the question is not about them.
    ("What is my weight now?", "user weighs 82 kg. Priya works at Acme.", _row()),
])
def test_memory_of_the_replaced_value(query, text, row):
    assert _is_memory_of(query, text, row) is True


@pytest.mark.parametrize("query,text,row", [
    # Something else from the same message.
    ("Where does the user work now?", "user works at the Harbor bakery", _row()),
    ("Where does Priya work now?", "Priya, the user's sister, works at Acme", _row()),
    ("How far do I ride now?", "user rides 3 miles to work", CATS),
    ("What do I weigh now?", "", _row()),
    # It also gives the current value.
    ("What is my weight now?", "user weighs 78 kg, down from 82 kg", _row()),
    ("Am I vegetarian now?", "user is no longer vegetarian", VEGETARIAN),
    # The question is about another part of the memory.
    ("Where do I work now?", "user weighs 82 kg and works at the Harbor bakery", _row()),
    ("Where do I work now?", "user weighs 82 kg, works at the Harbor bakery", _row()),
    ("How many cats do I have now?", "user weighs 82 kg. The user has two cats.", _row()),
    # The question names the old value, or someone the memory names.
    ("Do I still work at Acme now?", "user works at Acme", WORK),
    ("What does Acme make now?", "Acme makes robots; the user works at Acme", WORK),
    ("What is Priya doing now?", "Priya works at Acme with the user", WORK),
    # Someone else's value, or another thing with the same value, that the message also mentioned.
    ("Where does my sister work now?", "user's sister works at Acme", WORK),
    ("Is my wife vegetarian now?", "The user's wife is vegetarian", VEGETARIAN),
    ("How often do I go to the gym now?", "user goes to the gym 3 times a week", RUN),
    ("How many dogs do I have now?", "user has 3 dogs", CATS),
    # The question is not about the slot, so the rest of the memory may be what it needs.
    ("What is my current job?", "user weighs 82 kg and is a nurse", _row()),
    ("What medications am I on now?", "user weighs 82 kg; prescribed metformin 500 mg", _row()),
    ("What should I cook for dinner today?", "user is vegetarian and allergic to nuts", VEGETARIAN),
    ("What is my weight now?", "user weighs 82 kg. " + "x" * 2_000, _row()),
    ("What is my weight now?", "user weighs 82 kg", _row(stale_value="[]")),
    # A number inside another number, or in another unit of time, is not the value.
    ("What is my weight now?", "user weighs 182 kg", _row()),
    ("When do I wake up now?", "user wakes at 7:30 pm",
     _row("clock_time", "07:30", "06:00", attribute="wake_time", unit="", span="I wake up at 7:30")),
    ("What is my league record today?", "The user's league record is 13-2",
     _row("status", "3-2", "5-2", attribute="league_record", unit="", span="our record is 3-2")),
    ("What is my weight now?", "user weighs 82 kg", _row(stale_value=None)),
])
def test_other_memories_are_kept(query, text, row):
    assert _is_memory_of(query, text, row) is False


def test_memory_about_another_subject_with_the_same_number_is_kept():
    mine = _row("count", 3, 1, attribute="cars_owned", unit="", span="I own 3 cars")
    dads = {**mine, "subject_uuid": "dad", "subject_display": "dad", "view_value": "3"}
    query = "How many cars do I own now?"
    marked = mark_replaced_value_rows(query, [mine, dads], {"m": "dad owns 3 cars"})
    assert marked[0]["is_replaced_value_memory"] is False
    assert mark_replaced_value_rows(query, [mine, dads], {"m": "user and dad own 3 cars"})[0][
        "is_replaced_value_memory"] is True
    assert "is_replaced_value_memory" not in mine


def test_query_subjects():
    displays = {"u1": "user", "d1": "dad", "p1": ""}
    assert resolve_query_subjects("What is my weight now?", NS, displays, inferred_self=False) == {ME, "u1"}
    assert resolve_query_subjects("What do I weigh?", NS, {}, inferred_self=True) == {
        ME, inferred_self_uuid_for_namespace(NS)}
    assert resolve_query_subjects("How old is dad now?", NS, displays, inferred_self=False) == {"d1"}
    assert resolve_query_subjects("How old is granddad now?", NS, displays, inferred_self=False) == set()


async def _suppressed(query, rows, texts):
    backend = SimpleNamespace(suppressible_provenance=lambda **_: rows)
    service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=backend))
    candidates = [{"uuid": uuid, "name": name, "content": content} for uuid, (name, content) in texts.items()]
    return await RecallFrontierMixin._plan_view_authority_suppression(service, query, NS, candidates)


async def test_recall_drops_the_stale_value_and_keeps_its_neighbours() -> None:
    rows = [_row(candidate_uuid=uuid) for uuid in ("weight", "job", "sister")]
    texts = {
        "weight": ("body weight", "user weighs 82 kg"),
        "job": ("Harbor bakery", "user works at the Harbor bakery"),
        "sister": ("Priya", None),
    }
    assert await _suppressed("What is my weight now?", rows, texts) == {"weight"}


async def test_recall_question_about_me_keeps_another_subjects_value() -> None:
    rows = [_row("count", 3, 2, attribute="cars_owned", unit="", span="dad owns 3 cars",
                 subject_uuid="dad", subject_display="dad", candidate_uuid="cars")]
    texts = {"cars": ("cars", "dad owns 3 cars")}
    assert await _suppressed("How many cars do I own now?", rows, texts) == frozenset()
    assert await _suppressed("How many cars does dad own now?", rows, texts) == {"cars"}
