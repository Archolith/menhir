"""Recall labels a stated value that has changed since, and never removes or misreads a memory (#1672)."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from menhir.api.routes_support_recall import RecallMemory, SourceMemoryResponse
from menhir.config import MemorySettings
from menhir.domain.recall import ScoredMemory, SourceMemory, TemporalFact
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.temporal import RecallTemporalContext
from menhir.domain.value_change import MAX_LABELLED_CHANGES, ValueChange, as_value_change
from menhir.mcp.formatters import _compact_memory_item, _compact_scored_item
from menhir.mcp.tools.recall.recall_memories import _with_change_labels
from menhir.services import recall_pipeline_run, replaced_value_match as match
from menhir.services.recall_policies import _build_temporal_facts, label_and_collapse_self_tiers
from menhir.services.replaced_value_match import states_changed_value, value_changed
from menhir.services.value_change_labels import (
    FAILED_NOTE,
    change_sources,
    current_lines_first,
    label_recall,
)
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService
from tests.test_explicit_recall_limit_661 import _context_tool
from tests.test_replaced_value_match import CATS, RUN, START, VEGETARIAN, WORK, _row
from tests.test_scalar_history_recall import _setup_search_and_metadata

NOW = RecallTemporalContext(now=datetime(2026, 12, 1, tzinfo=timezone.utc))
COINS_LABEL = "user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb"


def _stored(row: dict, current: str, **over) -> dict:
    """A row of ``changed_values``: the slot's current value is the View's own text."""
    return {**row, "current_value": current, "current_display": None, "current_basis": None,
            "current_valid_at": "2026-07-20T00:00:00Z", **over}


def _coins(old: int = 20, new: int = 37, what: str = "rare coins", **over) -> dict:
    return _stored(
        _row("count", old, new, attribute=what.replace(" ", "_") + "_owned", unit="", span=f"I own {old} {what}",
             stale_valid_at="2026-01-01T00:00:00Z"),
        str(new), **{"current_valid_at": "2026-02-01T00:00:00Z", **over})


def _breakdown() -> RelevanceBreakdown:
    return RelevanceBreakdown(
        semantic_similarity=.5, adjacency_bonus=0., recency_bonus=0., prominence_bonus=0., conflict_bonus=0.,
        type_boost=0., preset="KNOWLEDGE", alpha=.2, beta=.1, gamma=.1, delta=0.)


def _memory(uuid: str, content: str, *, name: str = "note", facts: tuple[str, ...] = (), **over) -> ScoredMemory:
    return ScoredMemory(
        uuid=uuid, name=name, content=content, scope="PERSISTENT", memory_type="SEMANTIC", final_score=.5,
        breakdown=_breakdown(), temporal_facts=tuple(_fact(text) for text in facts), **over)


def _fact(text: str, role: str = "current_belief") -> TemporalFact:
    return TemporalFact(fact=text, valid_at=None, invalid_at=None, created_at=None, expired_at=None,
                        is_current_belief=role == "current_belief", temporal_role=role)


def _edge(node: str, fact: str, day: int = 1, *, expired: str | None = None, episodes: tuple[str, ...] = ()) -> dict:
    return {"node_uuid": node, "fact": fact, "valid_at": None, "invalid_at": expired,
            "created_at": f"2026-01-{day:02d}T00:00:00Z", "expired_at": expired, "episodes": list(episodes)}


class _Reader:
    def __init__(self, rows: dict[str, list[dict]] | Exception) -> None:
        self.rows, self.calls = rows, []

    def changed_values(self, **asked):
        self.calls.append(asked)
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


async def _label(query, results, sources=None, facts=(), *, rows=None, reader="rows", temporal=NOW, similarity=None):
    return await label_recall(
        _Reader(rows or {}) if reader == "rows" else reader, query, results, sources, list(facts), namespace="team",
        temporal=temporal, slot_similarity=similarity or {}, phases={})


def _source(uuid: str, content: str) -> SourceMemory:
    return SourceMemory(uuid=uuid, content=content, reference_time="2026-01-01", cosine=.8, source=None)


# --- What gets a label ------------------------------------------------------------------------------------

ENGINEERS = _stored(_row("count", 4, 5, attribute="engineers_led", unit="",
                         span="I lead a team of 4 engineers"), "5")
SAUCE = _stored(_row("status", "Sweet Baby Ray's", "Stubb's", attribute="bbq_sauce", unit="",
                     span="my go-to BBQ sauce is Sweet Baby Ray's"), "Stubb's")
LOUIS = _stored(_row("status", "St. Louis", "Dr. Phillips", attribute="home_city", unit="", span="I live in St. Louis"),
                "Dr. Phillips")
SHELF = _stored(_row("status", "above my bed", "in the hall", attribute="shelf_location", unit="",
                     span="I put the shelf above my bed"), "in the hall")


@pytest.mark.parametrize(("text", "row"), [
    ("user owns 20 rare coins", _coins()),
    ("The user now has 20 rare coins, most of them silver, and keeps them in a safe.", _coins()),
    ("I own 20 rare coins. Dana is a nurse. Priya owns 20 rare coins.", _coins()),
    ("the user leads a team of four engineers and enjoys it", ENGINEERS),
    ("user prefers Sweet Baby Ray's as BBQ sauce", SAUCE),
    ("user keeps the shelf above the user's bed", SHELF),
    ("The user and Dana own 3 cats", _stored(CATS, "4")),
    ("user works at Acme with Dana", _stored(WORK, "Globex")),
    ("user is vegetarian", _stored(VEGETARIAN, "false")),
    ("user runs three times a week", _stored(RUN, "5")),
    ("user starts work at 9:00 am", _stored(START, "10:00")),
    ("user weighs 82 kg", _stored(_row(), "78")),
    ("Dana is a nurse. The user owns 20 rare coins.", _coins()),
    ("In May the user weighed 82 kg", _stored(_row(), "78")),
    ("As of January 2026, the user owns 20 rare coins", _coins()),
    # What stands after the value, or in another clause, does not change it.
    ("The user has 3 cats, but no dogs", _stored(CATS, "4")),
    ("The user works at Acme and is going to a conference", _stored(WORK, "Globex")),
    ("The user bought a new coin and now owns 20 rare coins", _coins()),
    ("The user owns 20 rare coins and wants to sell them to Dana", _coins()),
    # The user's own report on themselves.
    ("The user mentioned that they own 20 rare coins", _coins()),
    ("The user said they have 20 rare coins.", _coins()),
    ("The user reported weighing 82 kg", _stored(_row(), "78")),
    ("On January 5, 2026, the user reported working at Acme", _stored(WORK, "Globex")),
    ("The user and their wife own 20 rare coins", _coins()),
    ("The user owns an iPhone 13", _stored(_row(
        "status", "iPhone 13", "Pixel 9", attribute="phone", unit="", span="I have an iPhone 13"), "Pixel 9")),
    ("The user's manager is Priya", _stored(_row(
        "status", "Priya", "Omar", attribute="manager", unit="", span="my manager is Priya"), "Omar")),
    ("The user is vegetarian and runs a blog", _stored(VEGETARIAN, "false")),
    ("The user owns 20 rare coins, about $5,000 worth", _coins()),
    # A full stop that ends no sentence.
    ("The user lives in St. Louis", LOUIS),
    ("The user's home city is St. Louis. It is hot there.", LOUIS),
])
def test_a_text_that_states_the_old_value_is_labelled(text, row):
    assert value_changed(row) and states_changed_value(text, row)


@pytest.mark.parametrize(("text", "name", "row"), [
    # Someone else's value.
    ("Priya owns 20 rare coins", None, _coins()),
    ("owns 20 rare coins", "Priya", _coins()),
    ("user's sister owns 20 rare coins", None, _coins()),
    ("user says Priya owns 20 rare coins", None, _coins()),
    ("her brother has 20 rare coins", None, _coins()),
    ("user's brothers own 20 rare coins", None, _coins()),
    ("Dana works at Acme", "Dana", _stored({**WORK, "stale_span": "Dana and I work at Acme"}, "Globex")),
    # Something else.
    ("user has 3 dogs", None, _stored(CATS, "4")),
    ("user waited 20 minutes", None, _coins()),
    ("Dana is a nurse", "Dana", _coins()),
    ("user wants to visit Acme park", None, _stored({**WORK, "stale_span": "I started at Acme"}, "Globex")),
    ("user is married to Dana, who works at Acme", None, _stored(WORK, "Globex")),
    ("user met Priya, who owns 20 rare coins", None, _coins()),
    ("user's mentor works at Acme", None, _stored({**WORK, "stale_span": "My mentor and I both work at Acme"}, "Globex")),
    ("user's landlord owns 20 rare coins", None, _coins()),
    ("user's fianc\u00e9 works at Acme", None, _stored(WORK, "Globex")),
    ("the user's flatmate runs three times a week", None, _stored(RUN, "5")),
    ("My flatmate's weight is 82 kg", None, _stored(_row(), "78")),
    ("In Berlin, Priya owns 20 rare coins", None, _coins()),
    ("The collector Priya owns 20 rare coins", "collector", _coins()),
    ("The user said Priya owns 20 rare coins", None, _coins()),
    ("The user mentioned their sister owns 20 rare coins", None, _coins()),
    # The value first, or another number.
    ("Acme employs Priya", None, _stored(WORK, "Globex")),
    ("In 2025, Priya owned 20 rare coins", None, _coins()),
    ("The user's 2 brothers own 20 rare coins", None, _coins()),
    ("One of the user's friends owns 20 rare coins", None, _coins()),
    ("Dana works at Acme", "Dana", _stored({**WORK, "stale_span": "works at Acme"}, "Globex")),
    # One message, two things: the slot is only one of them.
    ("user has 2 dogs", None, _stored({**CATS, "stale_value": "2", "stale_span": "I have 2 cats and 2 dogs"}, "3")),
    ("user swims 3 times a week", None, _stored({**RUN, "stale_span": "I run and swim 3 times a week"}, "5")),
    ("I own 200 rare stamps", None, _coins()),
    ("The user is allergic to cats and has 3 dogs", None, _stored(CATS, "4")),
    # The words of a yes/no slot in another statement.
    ("user runs a vegetarian blog", None, _stored(VEGETARIAN, "false")),
    ("user cooks vegetarian food for Dana", None, _stored(VEGETARIAN, "false")),
    # Not a statement that the user has them.
    ("user sold 20 rare coins", None, _coins()),
    ("user wants to own 20 rare coins", None, _coins()),
    ("user does not own 20 rare coins", None, _coins()),
    ("user dreams of owning 20 rare coins", None, _coins()),
    ("user saw 20 rare coins at a museum", None, _coins()),
    ("user needs 20 rare coins", None, _coins()),
    ("The user is married to a nurse", None, _stored(_row(
        "status", "nurse", "teacher", attribute="occupation", unit="", span="I'm a nurse"), "teacher")),
    ("The user babysits 3 cats", None, _stored(CATS, "4")),
    ("user stopped working at Acme", None, _stored(WORK, "Globex")),
    ("20% of the user's rare coins are silver", None, _coins()),
    ("user moved from St. Louis to Dr. Phillips", None, LOUIS),
    ("user is 20 years old and collects rare coins", None, _coins()),
    ("user paid $20 for rare coins", None, _coins()),
    # The current value, alone or beside the old one.
    ("user owns 37 rare coins", None, _coins()),
    ("user went from 20 to 37 rare coins", None, _coins()),
    ("", None, _coins()),
])
def test_a_text_about_someone_or_something_else_is_not_labelled(text, name, row):
    assert not states_changed_value(text, row, memory_name=name)


@pytest.mark.parametrize(("over", "why"), [
    ({"current_value": "20.0"}, "the same number"),
    ({"current_valid_at": "2025-12-01T00:00:00Z"}, "the current value is the older one"),
    ({"current_valid_at": "2026-01-01T00:00:00Z"}, "said at the same moment"),
    ({"current_basis": "counted"}, "at least seven that were mentioned replaces nothing"),
    ({"current_value": None}, "no current value"),
])
async def test_no_label_without_a_later_and_different_value(over, why):
    results, _, note = await _label(
        "coins?", [_memory("m", "user owns 20 rare coins")], rows={"m": [_coins(**over)]})
    assert (results[0].changed_values, note) == ((), None), why


def test_a_message_states_what_its_quote_says():
    said = "Dana and I met at noon. By the way, I own 20 rare coins, he has more."
    assert states_changed_value(said, _coins(), message=True)
    assert not states_changed_value(said.replace("20 rare coins", "200 rare stamps"), _coins(), message=True)


async def test_a_row_that_cannot_be_read_costs_only_its_own_label():
    long = "the shelf in the long corridor on the second floor, just beside the big window on the "
    shelf = _stored(_row("status", long + "left", None, attribute="shelf_location", unit="", span="x"), long + "right")
    memories = [_memory("m", "user owns 20 rare coins"), _memory("n", f"user's shelf location is {long}left")]
    results, _, note = await _label(
        "coins?", memories, rows={"m": [{**_coins(), "stale_value": None}, _coins()], "n": [shelf]})
    assert ([c.label for c in results[0].changed_values], results[1].changed_values, note) == ([COINS_LABEL], (), None)


def test_the_label_states_the_change_and_no_verdict():
    change = ValueChange("user", "rare coins owned", "20", "2026-01-01", "37", "2026-02-01")
    assert change.label == COINS_LABEL == as_value_change(asdict(change)).label
    assert (change.mark(named=False), change.mark(named=True)) == ("later 37", "rare coins owned: later 37")
    assert replace(change, subject="Dana").short_label == "Dana's rare coins owned: later 37"
    assert replace(change, new_date="2027-02-01").label.endswith("later 37 on 1 Feb 2027")
    same_day = replace(change, old_date="2026-01-01 09:30", new_date="2026-01-01 18:05")
    assert same_day.label == "user's rare coins owned: 20 on 1 Jan 2026 09:30, later 37 on 1 Jan 18:05"


# --- Labelling a recall -------------------------------------------------------------------------------------

async def test_every_text_that_states_the_change_carries_it():
    memories = [_memory("old", "user owns 20 rare coins", facts=("user owns 20 rare coins",)),
                _memory("new", "user owns 37 rare coins"), _memory("job", "Dana is a nurse")]
    message = _source("turn", "I own 20 rare coins")
    results, sources, note = await _label(
        "How many bikes do I own?", memories, (message,),
        rows={uuid: [_coins()] for uuid in ("old", "new", "job", "turn")})
    assert note is None
    assert [[c.label for c in m.changed_values] for m in results] == [[COINS_LABEL], [], []]
    assert [c.label for c in sources[0].changed_values] == [COINS_LABEL]
    assert results[0].temporal_facts[0].later_value == "rare coins owned: later 37"
    assert [m.content for m in results] == [m.content for m in memories]


async def test_only_the_three_changes_closest_to_the_question_are_labelled():
    things = ("stamps", "clocks", "rare coins", "maps", "rings")
    rows = [_coins(what=thing, subject_uuid="me") for thing in things]
    memories = [_memory(thing, f"user owns 20 {thing}") for thing in things]
    results, _, _ = await _label(
        "How many rare coins and maps?", memories, rows={t: [r] for t, r in zip(things, rows, strict=True)},
        similarity={("me", "rings_owned", "", "count", ""): .15})
    labelled = {m.uuid: m.changed_values[0].rank for m in results if m.changed_values}
    assert len(labelled) == MAX_LABELLED_CHANGES == 3
    assert labelled == {"rare coins": 1, "rings": 2, "maps": 3} or labelled == {"rare coins": 1, "maps": 3, "rings": 2}


async def test_a_value_said_twice_is_one_change_dated_from_the_last_time():
    again = _coins(stale_valid_at="2026-01-20T00:00:00Z")
    results, _, _ = await _label("coins?", [_memory("m", "user owns 20 rare coins")], rows={"m": [_coins(), again]})
    (change,) = results[0].changed_values
    assert (change.old_date, change.new_date) == ("2026-01-20", "2026-02-01")


async def test_a_question_about_a_past_date_is_left_as_it_is():
    """What is replaced now can be the answer for then, so it is neither labelled nor moved."""
    past = RecallTemporalContext.capture("2026-01-15")
    reader = _Reader({"m": [_coins()]})
    memories = [_memory("m", "user owns 20 rare coins\nuser owns 37 rare coins")]
    edges = [_edge("m", "user owns 20 rare coins", expired="2026-02-01T00:00:00Z")]
    results, _, note = await _label("coins?", memories, facts=edges, reader=reader, temporal=past)
    assert (results, note, reader.calls) == (memories, None, [])


async def test_an_old_line_that_nothing_else_shows_stays_within_the_excerpt():
    """List surfaces cut a memory to its first characters, so only a labelled line may fall behind them."""
    old, rest = "user owns 20 rare coins", [f"user keeps box {i} of the collection in a small safe" for i in range(5)]
    memory = _memory("m", "\n".join([old, *rest]))
    edges = [_edge("m", old, 1, expired="2026-02-01T00:00:00Z"), *(_edge("m", line, 2) for line in rest)]
    unlabelled, _, _ = await _label("coins?", [memory], facts=edges)
    assert unlabelled[0].content == memory.content
    labelled, _, _ = await _label("coins?", [memory], facts=edges, rows={"m": [_coins()]})
    assert labelled[0].content.splitlines() == [*rest, old] and labelled[0].changed_values


async def test_no_text_of_a_recall_is_kept_in_the_process():
    await _label("coins?", [_memory("m", "user owns 20 rare coins")], rows={"m": [_coins()]})
    assert not any(cached.cache_info().currsize for cached in (
        match._topic_words, match._slot_stems, match._sentences, match._numbers_in))


@pytest.mark.parametrize("reader", [None, _Reader({})])
async def test_the_graphs_own_marks_order_the_text_without_stored_values(reader):
    old, new = "user owns 20 rare coins", "user owns 37 rare coins"
    memory = _memory("m", f"{old}\n{new}", facts=(new,))
    edges = [_edge("m", old, 1, expired="2026-02-01T00:00:00Z"), _edge("m", new, 2)]
    results, _, note = await _label("coins?", [memory], facts=edges, reader=reader)
    assert (results[0].content, results[0].changed_values, note) == (f"{new}\n{old}", (), None)


async def test_a_failed_lookup_returns_the_recall_unlabelled_and_says_so():
    memories = [_memory("m", "user owns 20 rare coins")]
    results, sources, note = await _label("coins?", memories, reader=_Reader(RuntimeError("down")))
    assert (results, sources, note) == (memories, None, FAILED_NOTE)


def test_a_memory_is_looked_up_by_the_messages_that_stated_its_lines():
    memory = _memory("m", "fact one\nfact two", facts=("fact three",))
    edges = [_edge("m", f"fact {n}", episodes=(f"ep-{n}",)) for n in ("one", "two", "three")]
    known = change_sources([memory], (_source("turn", "hi"),), edges)
    assert (known.episode_uuids, known.memory_uuids) == (("turn", "ep-one", "ep-two", "ep-three"), ())
    # A line that is no stored fact can only be traced through the episodes that mention the memory.
    summary = change_sources([replace(memory, content="a summary")], None, edges)
    assert summary.memory_uuids == ("m",)
    assert change_sources([_memory("v", "x", view_kind="scalar_state")], None, []) == change_sources([], None, [])
    assert change_sources([replace(memory, memory_type="OBSERVATION")], None, []).assertion_ids == ("m",)


# --- Order inside a memory, and the fact slots ---------------------------------------------------------------

def test_current_lines_come_first_and_no_line_is_dropped():
    assert current_lines_first("old\nnew\nother", {"old"}) == "new\nother\nold"
    assert current_lines_first("old  text\n\nnew", {"old text"}) == "\nnew\nold  text"
    for unchanged in ("old", "old\nolder", "new", "", None):
        assert current_lines_first(unchanged, {"old", "older"}) == unchanged


async def test_a_summary_sentence_keeps_its_place():
    text = "user owns 20 rare coins\nThey are in a safe."
    results, _, _ = await _label("coins?", [_memory("m", text)], rows={"m": [_coins()]})
    assert results[0].content == text and results[0].changed_values[0].lines == (0,)


def _shown(edges, **options):
    return [(f.fact, f.temporal_role) for f in _build_temporal_facts(edges, **options).get("m", ())]


def test_replaced_facts_fill_only_the_slots_that_current_facts_leave():
    gone = "2026-03-01T00:00:00Z"
    replaced = [_edge("m", f"old {i}", 20 + i, expired=gone) for i in range(3)]
    current = [_edge("m", f"now {i}", 1 + i) for i in range(6)]
    default = {"include_invalidated": False, "replaced_last": True}
    assert [f for f, _ in _shown(replaced + current, **default)] == [f"now {i}" for i in (5, 4, 3, 2, 1)]
    assert _shown(replaced + current[:1], **default) == [
        ("now 0", "current_belief"), ("old 2", "superseded_belief"), ("old 1", "superseded_belief")]
    assert [f for f, _ in _shown(replaced + current[:4], **default)][-1] == "old 2"
    # The user's fact and the agent's copy of it take one slot, unless every fact is asked for.
    twins = [_edge("m", "User owns 20 coins.", 20, expired=gone), _edge("m", "the user owns 20 coins", 21, expired=gone)]
    assert [f for f, _ in _shown([*twins, *replaced[:1]], **default)] == ["the user owns 20 coins", "old 0"]
    assert len(_shown(twins, replaced_last=True)) == 2
    assert _shown([twins[0], _edge("m", "user owns 20 coins", 5)], **default) == [("user owns 20 coins", "current_belief")]
    # Labels off: the output from before.
    assert _shown(replaced + current[:1], include_invalidated=False) == [("now 0", "current_belief")]
    shown = _build_temporal_facts(replaced + current[:1], **default)["m"]
    assert [f.unrequested for f in shown] == [False, True, True]
    assert not any(f.unrequested for f in _build_temporal_facts(replaced, replaced_last=True)["m"])
    # Asked for replaced facts: the same five as before, those that still hold first.
    asked = _shown(replaced + current, replaced_last=True)
    assert sorted(asked) == sorted(_shown(replaced + current))
    assert [role for _, role in asked] == ["current_belief"] * 2 + ["superseded_belief"] * 3


def test_facts_that_differ_in_a_symbol_are_two_facts():
    gone = "2026-03-01T00:00:00Z"
    facts = [_edge("m", "codes in C++", 2, expired=gone), _edge("m", "codes in C#", 3)]
    assert [f for f, _ in _shown(facts, include_invalidated=False, replaced_last=True)] == ["codes in C#", "codes in C++"]


def test_a_current_inferred_fact_is_not_dropped_for_a_replaced_anchored_one():
    old, new = _fact("user owns 20 rare coins", "superseded_belief"), _fact("user owns 20 rare coins")
    anchored, inferred = replace(_memory("a", ""), temporal_facts=(old,)), replace(_memory("i", ""), temporal_facts=(new,))
    shown = label_and_collapse_self_tiers([anchored, inferred], anchored_uuid="a", inferred_uuid="i")
    assert shown[1].temporal_facts == (new,)
    before = label_and_collapse_self_tiers(
        [anchored, inferred], anchored_uuid="a", inferred_uuid="i", replaced_apart=False)
    assert before[1].temporal_facts == ()


# --- What callers receive --------------------------------------------------------------------------------------

def test_the_tool_shows_sentences_and_only_when_something_changed():
    change = ValueChange("user", "rare coins owned", "20", "2026-01-01", "37", "2026-02-01")
    fact = replace(_fact("user owns 20 rare coins"), later_value="37")
    memory = replace(_memory("m", "user owns 20 rare coins"), changed_values=(change,), temporal_facts=(fact,))
    for compact in (False, True):
        item = _compact_scored_item(memory, compact=compact)
        assert item["changed_values"] == [COINS_LABEL]
        assert "changed_values" not in _compact_scored_item(_memory("m", "x"), compact=compact)
    assert _compact_scored_item(memory)["temporal_facts"][0]["later_value"] == "37"
    entry = asdict(replace(_source("turn", "I own 20 rare coins"), changed_values=(change,)))
    spelled: set[str] = set()
    assert _with_change_labels(entry, spelled)["changed_values"] == [COINS_LABEL]
    assert _with_change_labels(entry, spelled)["changed_values"] == ["rare coins owned: later 37"]
    assert "changed_values" not in _with_change_labels(asdict(_source("turn", "hi")), spelled)
    startup = _compact_memory_item({"uuid": "m", "changed_values": [asdict(change)]}, tag="relevant")
    assert startup["changed_values"] == [COINS_LABEL]
    assert "changed_values" not in _compact_memory_item({"uuid": "m", "changed_values": []}, tag="recent")


def test_a_replaced_fact_nobody_asked_for_is_short_and_not_said_twice():
    stamps = {"valid_at": "2026-01-01T09:00:00Z", "invalid_at": "2026-02-01T10:00:00Z", "expired_at": "2026-02-02"}
    replaced = replace(_fact("user lived in Oslo", "superseded_belief"), unrequested=True, **stamps)
    covered = replace(_fact("user owns 20 rare coins", "superseded_belief"), unrequested=True, later_value="37")
    memory = replace(_memory("m", "x"), temporal_facts=(_fact("user is a nurse"), replaced, covered))
    asked = replace(memory, temporal_facts=tuple(replace(f, unrequested=False) for f in memory.temporal_facts))
    current, short = _compact_scored_item(memory)["temporal_facts"]
    assert current == _compact_scored_item(asked)["temporal_facts"][0]
    assert short == {"fact": "user lived in Oslo", "temporal_role": "superseded_belief",
                     "valid_at": "2026-01-01", "invalid_at": "2026-02-01"}
    # include_invalidated=true: everything, in full.
    assert [("expired_at" in f, f["fact"]) for f in _compact_scored_item(asked)["temporal_facts"]] == [
        (True, "user is a nurse"), (True, "user lived in Oslo"), (True, "user owns 20 rare coins")]


def test_the_rest_response_carries_the_fields():
    change = asdict(ValueChange("user", "rare coins owned", "20", "2026-01-01", "37", "2026-02-01"))
    source = SourceMemoryResponse(**{**asdict(_source("turn", "x")), "changed_values": [change]})
    assert source.changed_values[0].new_value == "37"
    assert RecallMemory.model_fields["changed_values"].default is None


# --- Wired into recall --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("enabled", [True, False])
async def test_recall_labels_its_results(stub_graphiti_client, stub_memory_graph_adapter, enabled):
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    fact = "user owns 20 rare coins"
    stub_memory_graph_adapter.fetch_temporal_facts = lambda uuids, **_: [
        _edge("entity-1", fact, episodes=("ep",)), _edge("entity-1", "user sold a bike", 2, expired="2026-01-05T00:00:00Z")]
    reader = _Reader({"ep": [_coins()]})
    stub_memory_graph_adapter.backend = reader
    service = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                            scoring_service=ScoringService(), scalar_view_authority_enabled=True)
    result = await service.recall("coins?", tuning=RetrievalTuningConfig(enable_change_labels=enabled))
    memory = next(m for m in result.results if m.uuid == "entity-1")
    assert [c.label for c in memory.changed_values] == ([COINS_LABEL] if enabled else [])
    assert [(f.fact, f.later_value, f.temporal_role) for f in memory.temporal_facts] == [
        (fact, "rare coins owned: later 37" if enabled else None, "current_belief"),
        *([("user sold a bike", None, "superseded_belief")] if enabled else [])]
    assert bool(reader.calls) is enabled


async def test_messages_are_labelled_when_no_memory_is_found(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch):
    message = _source("turn", "I own 20 rare coins")
    monkeypatch.setattr(recall_pipeline_run, "_build_source_memories", AsyncMock(return_value=((message,), None, 0)))
    stub_graphiti_client.search_scored_results = []
    stub_memory_graph_adapter.backend = _Reader({"turn": [_coins()]})
    service = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                            scoring_service=ScoringService(), scalar_view_authority_enabled=True)
    result = await service.recall("coins?", tuning=RetrievalTuningConfig())
    assert not result.results and [c.label for c in result.source_memories[0].changed_values] == [COINS_LABEL]


@pytest.mark.parametrize("value", ["true", "false"])
def test_the_setting_reaches_recall(monkeypatch, value):
    monkeypatch.setenv("MENHIR_RECALL_CHANGE_LABELS_ENABLED", value)
    assert MemorySettings.from_env().retrieval_tuning().enable_change_labels is (value == "true")


async def test_the_startup_tool_shows_the_label(monkeypatch):
    tool, backend = _context_tool(monkeypatch)
    change = asdict(ValueChange("user", "rare coins owned", "20", "2026-01-01", "37", "2026-02-01"))
    backend.recall.return_value = {"results": [
        {"uuid": "m", "name": "coins", "content": "user owns 20 rare coins", "changed_values": [change]}]}
    backend.fetch_memory_by_uuid = AsyncMock(return_value={"uuid": "m"})
    payload = json.loads(await tool.execute(reader_id="bot", query="coins"))
    assert payload["relevant"][0]["changed_values"] == [COINS_LABEL]
