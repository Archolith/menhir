"""The packed context shows the change labels, and they never cost a memory its place (#1672)."""

from __future__ import annotations

import re
from dataclasses import replace

from menhir.domain.recall import SourceMemory, TemporalFact
from menhir.domain.value_change import ValueChange
from tests.test_context_builder import _build_service, _mem, _recall_result

COINS = ValueChange("user", "rare coins owned", "20", "2026-01-01", "37", "2026-02-01")
RENT = ValueChange("user", "monthly rent", "1500 usd", "2026-01-05", "1700 usd", "2026-03-01", rank=2)
LABEL = "[user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb]"


def _fact(text: str, role: str = "current_belief", later: str | None = None) -> TemporalFact:
    return TemporalFact(fact=text, valid_at="2026-01-01", invalid_at=None, created_at=None, expired_at=None,
                        is_current_belief=role == "current_belief", temporal_role=role, later_value=later)


def _labelled(uuid: str, content: str, *changes: ValueChange, lines: tuple[int, ...] = (0,), facts=()):
    return replace(_mem(uuid, "collection", content, .9), temporal_facts=tuple(facts),
                   changed_values=tuple(replace(change, lines=lines) for change in changes))


def _source(uuid: str, content: str, *changes: ValueChange) -> SourceMemory:
    return SourceMemory(uuid, content, "2026-01-01", .9, None, rank=1, changed_values=changes)


async def _context(result, budget=10_000):
    return await _build_service(result).build_context("How many coins do I own now?", max_tokens=budget)


async def test_the_change_is_spelled_out_once_before_the_text_and_marked_after():
    result = replace(
        _recall_result([
            _labelled("a", "user owns 20 rare coins\nthey are silver", COINS,
                      facts=[_fact("user owns 20 rare coins", later="rare coins owned: later 37")]),
            _labelled("b", "silver ones\nuser has 20 rare coins", COINS, lines=(1,)),
        ]), source_memories=(_source("s", "I own 20 rare coins", COINS),))
    text = (await _context(result)).context
    assert text.count(LABEL) == 1
    assert f"[Memory 1] collection {LABEL}: user owns 20 rare coins\nthey are silver\n" in text
    assert "[Memory 2] collection: silver ones\nuser has 20 rare coins [later 37]\n" in text
    assert "| I own 20 rare coins [later 37]" in text
    # The graph never marked this fact, so calling it a current belief would contradict the label.
    assert "| user owns 20 rare coins | belief: later 37" in text


async def test_a_source_message_is_labelled_when_no_memory_is():
    result = replace(_recall_result([]), source_memories=(_source("s", "I own 20 rare coins", COINS),))
    assert f"| I own 20 rare coins {LABEL}" in (await _context(result)).context


async def test_a_replaced_fact_keeps_the_graphs_own_mark():
    memory = _labelled("a", "x", COINS, facts=[_fact("user owns 20 rare coins", "superseded_belief", "rare coins owned: later 37")])
    assert "| belief: superseded belief" in (await _context(_recall_result([memory]))).context


def _crowded():
    memories = [
        _labelled("a", "user owns 20 rare coins", COINS, facts=[
            _fact("user keeps them in a safe"), _fact("user owns 20 rare coins", later="rare coins owned: later 37")]),
        _labelled("b", "user pays 1500 a month", RENT, facts=[
            _fact("user pays 1500 a month", later="monthly rent: later 1700 usd"), _fact("user lived in Oslo", "superseded_belief")]),
        _mem("c", "nurse", "Dana is a nurse", .8),
    ]
    sources = (_source("s", "I own 20 rare coins", COINS), _source("t", "My rent is 1500", RENT))
    return replace(_recall_result(memories), source_memories=sources, note="Some lanes were slow.")


def _plain(result):
    """The same recall without labels."""
    bare = [replace(m, changed_values=(), temporal_facts=tuple(replace(f, later_value=None) for f in m.temporal_facts))
            for m in result.results]
    return replace(result, results=bare,
                   source_memories=tuple(replace(s, changed_values=()) for s in result.source_memories))


def _lines(text: str) -> set[str]:
    """What each entry says, without the labels and the belief that a label replaces."""
    said = re.sub(r" \[[^\]]*later [^\]]*\]|\| belief: .*", "", text)
    return {re.sub(r"^\[Memory \d+\] ", "", line).strip() for line in said.splitlines() if line.strip()}


ENTRIES = ("user owns 20 rare coins", "user pays 1500 a month", "Dana is a nurse", "| I own 20 rare coins",
           "| My rent is 1500", "Memory note:")


async def test_no_budget_shows_less_with_labels_than_without():
    result, before = _crowded(), _plain(_crowded())
    labelled_when_cut = 0
    for budget in range(20, 420, 3):
        shown, plain = await _context(result, budget), await _context(before, budget)
        assert set(shown.memory_ids) >= set(plain.memory_ids), budget
        lost = [entry for entry in ENTRIES if entry in plain.context and entry not in shown.context]
        assert not lost, (budget, lost)
        if "superseded belief" in plain.context:
            assert "user lived in Oslo" in shown.context, budget  # Nothing else says it was replaced.
        labelled_when_cut += "later 37" in shown.context and "Dana" not in shown.context
    assert labelled_when_cut, "the closest change is still labelled in budgets too small for everything"


async def test_a_fact_line_goes_only_when_the_text_says_the_same():
    """The fact on Otto, and the rent whose own label did not fit, are said nowhere else."""
    memory = _labelled("a", "user owns 20 rare coins", COINS, replace(RENT, lines=()), facts=[
        _fact("user owns 20 rare coins", later="rare coins owned: later 37"),
        _fact("user owns 20 rare coins, inherited from Otto", later="rare coins owned: later 37"),
        _fact("user pays 1500 usd rent to Dana", later="monthly rent: later 1700 usd")])
    result = replace(_recall_result([memory]), source_memories=())
    trimmed = 0
    for budget in range(20, 260, 2):
        shown, plain = await _context(result, budget), await _context(_plain(result), budget)
        assert _lines(shown.context) >= _lines(plain.context) - {
            "- 2026-01-01 | user owns 20 rare coins"}, budget
        trimmed += LABEL in shown.context and shown.context.count("| user owns 20 rare coins |") == 0
    assert trimmed


async def test_copies_combine_as_they_do_without_labels():
    coins, safe = _fact("user owns 20 rare coins"), _fact("they are in a safe")
    copy = replace(_mem("a", "coins", "user owns 20 rare coins today", .95), temporal_facts=(coins, safe))
    kept = _labelled("b", "user owns 20 rare coins today.", COINS, facts=[  # The labelled fact sorts last.
        safe, replace(coins, later_value="rare coins owned: later 37")])
    context = await _context(_recall_result([copy, kept]))
    assert context.memory_ids == ["a"] and LABEL in context.context
    # Behind an entry that spelled the change out, the copy that stays still gets the mark.
    first = _labelled("f", "20 rare coins is what the user has", COINS)
    longer = replace(copy, content="user owns 20 rare coins today, and they are\nall silver")
    text = (await _context(_recall_result([first, longer, replace(kept, content=longer.content.replace("\n", " "))]))).context
    assert "all silver [later 37]" in text


async def test_several_messages_with_one_change_spell_it_once():
    sources = tuple(_source(f"s{i}", f"I own 20 rare coins {i}", COINS) for i in range(3))
    text = (await _context(replace(_recall_result([]), source_memories=sources))).context
    assert text.count(LABEL) == 1 and text.count("[later 37]") == 2


async def test_a_text_with_two_changes_names_each():
    first = _labelled("a", "user owns 20 rare coins and pays 1500", COINS, RENT)
    both = _labelled("b", "20 rare coins, 1500 rent", COINS, RENT, facts=[
        _fact("both", later="rare coins owned: later 37; monthly rent: later 1700 usd")])
    text = (await _context(_recall_result([first, both]))).context
    assert "20 rare coins, 1500 rent [rare coins owned: later 37] [monthly rent: later 1700 usd]\n" in text
    assert "| both | belief: rare coins owned: later 37; monthly rent: later 1700 usd" in text


async def test_a_later_value_never_stands_before_its_label():
    facts = [_fact("user pays 1500 usd rent to Dana", later="monthly rent: later 1700 usd")]
    memory = _labelled("a", "user owns 20 rare coins", COINS, replace(RENT, lines=()), facts=facts)
    for budget in range(20, 260, 2):
        text = (await _context(_recall_result([memory]), budget)).context
        assert "belief: later 1700 usd" not in text or "monthly rent: 1500 usd on" in text, budget


async def test_without_changes_the_context_is_what_it_was():
    plain = _plain(_crowded())
    text = (await _context(plain)).context
    assert "later" not in text and text.count("current belief") == 3
