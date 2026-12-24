"""The packed context shows the change labels, and they never cost a memory its place (#1672)."""

from __future__ import annotations

from dataclasses import replace

import pytest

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
                      facts=[_fact("user owns 20 rare coins", later="37")]),
            _labelled("b", "silver ones\nuser has 20 rare coins", COINS, lines=(1,)),
        ]), source_memories=(_source("s", "I own 20 rare coins", COINS),))
    text = (await _context(result)).context
    assert text.count(LABEL) == 1
    assert f"[Memory 1] collection {LABEL}: user owns 20 rare coins\nthey are silver\n" in text
    assert "[Memory 2] collection: silver ones\nuser has 20 rare coins [later 37]\n" in text
    assert "| I own 20 rare coins [later 37]" in text
    # The graph never marked this fact, so calling it a current belief would contradict the label.
    assert "| user owns 20 rare coins | belief: later value 37" in text


async def test_a_source_message_is_labelled_when_no_memory_is():
    result = replace(_recall_result([]), source_memories=(_source("s", "I own 20 rare coins", COINS),))
    assert f"| I own 20 rare coins {LABEL}" in (await _context(result)).context


async def test_a_replaced_fact_keeps_the_graphs_own_mark():
    memory = _labelled("a", "x", COINS, facts=[_fact("user owns 20 rare coins", "superseded_belief", "37")])
    assert "| belief: superseded belief" in (await _context(_recall_result([memory]))).context


def _crowded():
    memories = [
        _labelled("a", "user owns 20 rare coins", COINS, facts=[_fact("user owns 20 rare coins", later="37")]),
        _labelled("b", "user pays 1500 a month", RENT, facts=[
            _fact("user pays 1500 a month", later="1700 usd"), _fact("user lived in Oslo", "superseded_belief")]),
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


async def test_without_changes_the_context_is_what_it_was():
    plain = _plain(_crowded())
    text = (await _context(plain)).context
    assert "later" not in text and text.count("current belief") == 2
