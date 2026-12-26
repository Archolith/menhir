"""Suppression drops only a memory of the replaced value the question is about (#568, #1253)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services.recall_support_frontier import RecallFrontierMixin
from menhir.services.replaced_value_match import _states_value, is_current_value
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

RENT = _row("money", 1500, 1700, attribute="monthly_rent", unit="usd", span="my rent is $1,500")

START = _row("clock_time", "09:00", "10:00", attribute="work_start", unit="", span="I start work at 9:00")


def _is_memory_of(query, text, row):
    return mark_replaced_value_rows(query, [row], {"m": text})[0]["is_replaced_value_memory"]


@pytest.mark.parametrize("query,text,row", [
    ("What is my weight now?", "user weighs 82 kg", _row()),
    ("What is my weight now?", "The user's weight is 82kg.", _row()),
    ("What is my weight now?", "The user currently weighs 82 kilograms", _row()),
    ("How many cats do I have now?", "user has three cats", CATS),
    ("How many cats do I have now?", "user owns 3 cats", CATS),
    ("What do I do now?", "user is a nurse",
     _row("status", "nurse", "teacher", attribute="occupation", unit="", span="I'm a nurse")),
    ("When do I wake up now?", "user wakes up at 12:15 am",
     _row("clock_time", "00:15", "06:00", attribute="wake_time", unit="", span="I wake up at 12:15 am")),
    ("How often do I drink coffee now?", "user drinks coffee twice a day",
     _row("frequency", 2, 1, attribute="coffee_frequency", unit="per day", span="I drink coffee twice a day")),
    ("Do I smoke now?", "user does not smoke",
     _row("boolean", False, True, attribute="smokes", unit="", span="I do not smoke")),
    ("How long do I nap now?", "user naps 45 minutes",
     _row("duration", 2700, 1200, attribute="nap", unit="seconds", span="I nap 45 minutes")),
    ("What is my desk height now?", "the office desk is 82 cm",
     _row(attribute="height", unit="cm", scope="office desk", span="82")),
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
    ("How often do I run now?", "User runs three times per week", RUN),
    ("What is my rent now?", "User pays $1,500 per month in rent", RENT),
    ("Where does Priya work now?", "Priya works at Acme",
     {**WORK, "subject_uuid": "p", "subject_display": "Priya", "stale_span": "Priya works at Acme"}),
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
    # The memory says something else too, whatever the question's words are.
    ("Where do I work now?", "user weighs 82 kg and works at the Harbor bakery", _row()),
    ("What is my current job?", "user weighs 82 kg and is a nurse", _row()),
    ("What should I eat today, given my weight?", "user weighs 82 kg and is allergic to nuts", _row()),
    ("What should I cook for dinner today?", "user is vegetarian and allergic to nuts", VEGETARIAN),
    ("Who do I work with now?", "user works at Acme with Dana", WORK),
    ("What is my weight now?", "user weighs 82 kg. Priya works at Acme.", _row()),
    ("What is my weight now?", "user's goal weight is 82 kg", _row()),
    ("What is my weight now?", "user weighs 82 kg, 21 percent of it fat", _row()),
    ("How many cats do I have now?", "user has 3 cats for 2", CATS),
    # It does not say that the value holds.
    ("Am I vegetarian now?", "user was vegetarian", VEGETARIAN),
    ("Do I smoke now?", "user smokes",
     _row("boolean", False, True, attribute="smokes", unit="", span="I do not smoke")),
    ("Where do I work now?", "user does not work at Acme", WORK),
    ("Where do I work now?", "user wants to work at Acme", WORK),
    # Someone else's value, or another thing with the same value, that the message also mentioned.
    ("Where does my sister work now?", "user's sister works at Acme", WORK),
    ("Where does Dana work now?", "Dana works at Acme",
     {**WORK, "stale_span": "my friend Dana and I work at Acme"}),
    ("Where does my sister work now?", "user's sister works at Acme",
     {**WORK, "stale_span": "my sister and I work at Acme"}),
    ("Is my wife vegetarian now?", "The user's wife is vegetarian", VEGETARIAN),
    ("How often do I go to the gym now?", "user goes to the gym 3 times a week", RUN),
    ("How many dogs do I have now?", "user has 3 dogs", CATS),
    ("Which card do I use now?", "user uses 3 cards",
     _row("count", 3, 1, attribute="cars_owned", unit="", span="I own 3 cars")),
    ("Where does Dana work now?", "Dana works at Acme", {**WORK, "stale_span": "dana and i work at acme"}),
    ("Where do my brothers work now?", "user's brothers work at Acme",
     {**WORK, "stale_span": "my brothers like me work at Acme"}),
    ("Where does my partner work now?", "user's partner works at Acme",
     {**WORK, "stale_span": "I work part time at Acme"}),
    ("What does she weigh now?", "she weighs 82 kg", _row()),
    ("How many plants do I have now?", "user has 5 plants",
     _row("count", 5, 4, attribute="meal_plans", unit="", span="I have 5 meal plans")),
    # A quote with a second fact does not make that fact part of the slot.
    ("What pets do I have now?", "user has 3 cats and a dog", {**CATS, "stale_span": "I have 3 cats and a dog"}),
    ("Which medicine do I take now?", "user weighs 82 kg, takes metformin",
     _row(span="I weigh 82 kg, take metformin")),
    ("Where does Dana work now?", "Dana works at Acme", {**WORK, "stale_span": "I work at Acme near Dana"}),
    ("Where does my sister work now?", "user's sister works at Acme",
     {**WORK, "stale_span": "I work at Acme near my sister"}),
    ("Where does he work now?", "he works at Acme", WORK),
    # It shares only the value with the slot.
    ("What health conditions do I have now?", "user has ADHD",
     _row("status", "ADHD", "sleep", attribute="thesis_topic", unit="", span="my thesis is about ADHD")),
    ("Which car do I have now?", "user has a Tesla",
     _row("status", "Tesla", "Rivian", attribute="employer", unit="", span="I work at Tesla")),
    ("What health conditions do I have now?", "user has ADHD",
     _row("status", "ADHD", "sleep", attribute="thesis_topic", unit="", span="")),
    ("What did my phone cost now?", "user's phone cost $600",
     _row("money", 600, 700, attribute="insurance", unit="usd", span="insurance is $600")),
    ("What can I eat now?", "user is vegan",
     _row("status", "vegan", "keto", attribute="meal_kit", unit="", span="my kit is vegan, delivered weekly")),
    ("How many cars are there now?", "user owns 3 cars",
     _row("count", 3, 2, attribute="cars_owned", unit="", span="dad owns 3 cars", subject_uuid="dad",
          subject_display="dad")),
    ("How long is my second shift now?", "user's second shift is 8 hours",
     _row("duration", 28800, 21600, attribute="shift", unit="seconds", span="my shift is 8 hours")),
    # A second time, duration or count.
    ("When is my evening dose now?", "user takes insulin at 7:00 am and 7 pm",
     _row("clock_time", "07:00", "08:00", attribute="insulin_time", unit="", span="I take insulin at 7:00")),
    ("When do I finish work now?", "user starts work at 9:00, 17:30 finish", START),
    ("When do I finish work now?", "user works 9:00 am to 5:30 pm", START),
    ("When do I take pills now?", "user starts work at 9:00 am, 9:00 pm", START),
    ("How many hours a week do I work now?", "user works 8 hours a day, 40 hours a week",
     _row("duration", 28800, 21600, attribute="workday", unit="", span="I work 8 hours a day")),
    ("How often do I run in a month now?", "user runs 3 times a week, 10 times a month", RUN),
    ("Which version is Atlas on now?", "user has version 3.11.4",
     _row("status", "3.11", "3.12", attribute="version", unit="", span="version 3.11")),
    ("What is my nap now?", "user naps", _row("duration", [], 5, attribute="nap", unit="", span="I nap")),
    # The question names the old value.
    ("Do I still work at Acme now?", "user works at Acme", WORK),
    ("What does Acme make now?", "user works at Acme", WORK),
    ("Am I still at 82 kg now?", "user weighs 82 kg", _row()),
    # Text that is too long to read, or no value at all.
    ("What is my weight now?", "user weighs 82 kg" + " " * 2_000, _row()),
    ("What is my weight now?" + " " * 2_000, "user weighs 82 kg", _row()),
    ("What is my weight now?", "", _row(stale_value="[]")),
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


def test_marking_reads_each_row_and_leaves_the_input_alone():
    mine = _row("count", 3, 1, attribute="cars_owned", unit="", span="dad and I own 3 cars each")
    dads = {**mine, "subject_uuid": "dad", "subject_display": "dad"}
    marked = mark_replaced_value_rows("How many cars now?", [mine, dads], {"m": "dad owns 3 cars"})
    assert [row["is_replaced_value_memory"] for row in marked] == [False, True]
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
        "weight": ("weight", "user weighs 82 kg"),
        "job": ("Harbor bakery", "user works at the Harbor bakery"),
        "sister": ("Priya", "weighs 82 kg"),
    }
    assert await _suppressed("What is my weight now?", rows, texts) == {"weight"}


async def test_recall_question_about_me_keeps_another_subjects_value() -> None:
    rows = [_row("count", 3, 2, attribute="cars_owned", unit="", span="dad owns 3 cars",
                 subject_uuid="dad", subject_display="dad", candidate_uuid="cars")]
    texts = {"cars": ("cars", "dad owns 3 cars")}
    assert await _suppressed("How many cars do I own now?", rows, texts) == frozenset()
    assert await _suppressed("How many cars does dad own now?", rows, texts) == {"cars"}


@pytest.mark.parametrize(("stated", "current", "same"), [
    ("1500.00", "1500", True),
    ('"Nurse"', "nurse", True),
    ("[1, 2]", "1-2", True),
    ("true", "true", True),
    ("20", "37", False),
    ('"3.10"', "3.10", True),
    ('"3.1"', "3.10", False),
])
def test_a_stated_value_is_compared_with_the_views_own_text(stated, current, same):
    assert is_current_value(stated, current) is same


@pytest.mark.parametrize(("attribute", "text", "value", "stated"), [
    ("cat_allergy", "user has cats but no allergy", False, False),
    ("cat_allergy", "user has no allergy to cats", False, True),
    ("cat_allergy", "user has cats but no dog allergy", False, False),
    ("cat_allergy", "user has cats but no allergy", True, False),
    ("cat_allergy", "user has an allergy to cats", True, True),
    ("cat_allergy", "user has an allergy to cats", False, False),
    ("volunteer_shelter", "user volunteers at a no-kill shelter", True, True),
    ("never_smoked", "user has never smoked", True, True),
    ("never_smoked", "user has never smoked", False, False),
])
def test_a_boolean_text_states_the_slots_value(attribute, text, value, stated):
    row = {"value_kind": "boolean", "attribute": attribute}
    assert _states_value(row, value, text) is stated
