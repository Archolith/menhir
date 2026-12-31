"""Offline tests: facts that have not started yet are listed apart from current ones (#1911)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from menhir.services import entity_profile_service as svc
from tests.test_entity_profile import (
    D1,
    D2,
    D3,
    NOW,
    SECRET,
    FakeAdapter,
    conflict,
    entity,
    fact,
    profile,
    replaced,
)

BEFORE = datetime(2026, 12, 30, tzinfo=timezone.utc)
MOVE = "2027-03-01T00:00:00+00:00"
MOVE_DAY = datetime(2027, 3, 1, tzinfo=timezone.utc)
AFTER = datetime(2027, 3, 2, tzinfo=timezone.utc)
LATER = "2027-06-01T00:00:00+00:00"


def uuids(facts):
    return [f.uuid for f in facts]


def paris_ending():
    """Paris with a stated end ahead, not withdrawn in the store."""
    return fact("paris", "lives in Paris", invalid_at=MOVE)


def paris_replaced():
    """Paris as Graphiti stores it once Rome is known: withdrawn at once, ended at the move."""
    return replaced("paris", "lives in Paris", "rome", invalid_at=MOVE)


def rome(**over):
    return fact("rome", "lives in Rome", valid_at=MOVE, **over)


def paris_reason_not_recorded():
    """The same, as a default install or FalkorDB stores it: no ``ended_by_*`` properties."""
    return replaced("paris", "lives in Paris", None, reason=None, invalid_at=MOVE)


def paris_undated():
    """Replaced by Rome, with no start date of its own."""
    return replaced("paris", "lives in Paris", "rome", valid_at=None, invalid_at=MOVE)


@pytest.mark.parametrize("paris", [paris_ending, paris_replaced, paris_reason_not_recorded, paris_undated])
async def test_only_paris_is_current_before_the_move_and_only_rome_after(paris):
    adapter = FakeAdapter(facts=[rome(), paris()])

    before = await profile(adapter, now=BEFORE)
    assert (uuids(before.facts), uuids(before.upcoming_facts)) == (["paris"], ["rome"])
    assert before.past_facts == ()
    assert before.upcoming_facts[0].valid_at == MOVE

    for day in (MOVE_DAY, AFTER):
        after = await profile(adapter, now=day)
        assert (uuids(after.facts), after.upcoming_facts) == (["rome"], ())
        past = [*after.past_facts, *after.facts[0].replaces]
        assert uuids(past) == ["paris"]


async def test_replaced_fact_stays_current_when_its_replacement_is_read_by_uuid():
    adapter = FakeAdapter(facts=[paris_replaced()], by_uuid=[rome()])
    result = await profile(adapter, now=BEFORE)
    assert uuids(result.facts) == ["paris"]
    assert (result.upcoming_facts, result.past_facts) == ((), ())


async def test_withdrawn_fact_holds_until_its_end_unless_it_ends_by_itself():
    rows = [
        replaced("a", "a", "gone", invalid_at=MOVE),
        replaced("b", "b", None, reason="own_end", invalid_at=MOVE),
        replaced("c", "c", None, reason=None, invalid_at=MOVE),
    ]
    result = await profile(FakeAdapter(facts=rows), now=BEFORE)
    assert sorted(uuids(result.facts)) == ["a", "c"]
    assert uuids(result.past_facts) == ["b"]


@pytest.mark.parametrize("over", [
    {"invalid_at": None}, {"invalid_at": "someday"}, {"invalid_at": D3},
    {"invalid_at": MOVE, "valid_at": None}, {"invalid_at": MOVE, "valid_at": MOVE},
])
async def test_withdrawn_fact_without_usable_dates_is_still_past(over):
    row = replaced("a", "a", None, **({"reason": None} | over))
    result = await profile(FakeAdapter(facts=[row]), now=BEFORE)
    assert result.facts == result.upcoming_facts == ()
    assert uuids(result.past_facts) == ["a"]


async def test_changed_plans_keep_the_old_fact_current_and_order_upcoming_soonest_first():
    rome_then_milan = replaced("rome", "lives in Rome", "milan", invalid_at=LATER, valid_at=MOVE)
    milan = fact("milan", "lives in Milan", valid_at=LATER)
    result = await profile(
        FakeAdapter(facts=[milan, rome_then_milan, paris_replaced()]), now=BEFORE)
    assert uuids(result.facts) == ["paris"]
    assert uuids(result.upcoming_facts) == ["rome", "milan"]


async def test_plan_replaced_for_the_same_date_never_starts():
    cancelled = replaced("rome", "lives in Rome", "milan", invalid_at=MOVE, valid_at=MOVE)
    milan = fact("milan", "lives in Milan", valid_at=MOVE)
    result = await profile(FakeAdapter(facts=[milan, cancelled, paris_replaced()]), now=BEFORE)
    assert uuids(result.facts) == ["paris"]
    assert uuids(result.upcoming_facts) == ["milan"]
    assert uuids(result.past_facts) == ["rome"]


@pytest.mark.parametrize("valid_at", [None, "", "not a date", NOW.isoformat()])
async def test_missing_unreadable_or_reached_start_counts_as_started(valid_at):
    result = await profile(FakeAdapter(facts=[fact("f1", "likes tea", valid_at=valid_at)]))
    assert (uuids(result.facts), result.upcoming_facts) == (["f1"], ())


async def test_upcoming_fact_gives_no_relation_or_brief_fact():
    adapter = FakeAdapter(
        entities={"ent-1": entity()},
        facts=[fact("f1", "will be Sam's mother", valid_at=MOVE, relation="MOTHER_OF"),
               fact("f2", "likes tea")],
        entity_kinds={"ent-2": "person"})
    result = await profile(adapter, now=BEFORE)
    assert uuids(result.upcoming_facts) == ["f1"]
    assert [r.fact_uuid for r in result.relations if r.fact_uuid == "f1"] == []
    brief = svc.read_entity_brief(
        adapter, uuid="ent-1", namespace="ns", max_names=5, max_relations=5, max_facts=5,
        now=BEFORE)
    assert brief["sample_facts"] == ["likes tea"]
    assert not any("mother" in phrase for phrase in brief["relations"])


async def test_recall_profile_lists_upcoming_apart():
    result = await svc.run_entity_profile_recall(
        FakeAdapter(facts=[rome(), paris_replaced()]), subject="ent-1", namespace="ns", now=BEFORE)
    assert (uuids(result.facts), uuids(result.upcoming_facts)) == (["paris"], ["rome"])


async def test_dispute_with_an_upcoming_fact_is_still_shown():
    result = await profile(
        FakeAdapter(facts=[rome(), fact("paris", "lives in Paris")],
                    conflicts=[conflict("paris", "rome")]), now=BEFORE)
    (dispute,) = result.disputed_facts
    assert (dispute.kept_uuid, dispute.cause_uuid) == ("paris", "rome")
    assert result.facts[0].disputed and result.upcoming_facts[0].disputed


async def test_settled_replacement_is_not_shown_as_a_dispute():
    result = await profile(
        FakeAdapter(facts=[rome(), paris_replaced()], conflicts=[conflict("paris", "rome")]),
        now=BEFORE)
    assert uuids(result.facts) == ["paris"]
    assert result.disputed_facts == ()
    assert not result.facts[0].disputed and not result.upcoming_facts[0].disputed


async def test_payload_strips_upcoming_like_facts_and_omits_it_when_empty():
    adapter = FakeAdapter(facts=[
        fact("rome", f"key {SECRET}", valid_at=MOVE, episodes=("ep-1",)), paris_ending()])
    payload = svc.profile_payload(await profile(adapter, now=BEFORE))
    (item,) = payload["upcoming_facts"]
    assert SECRET not in item["text"]
    assert item["valid_at"] == MOVE
    assert "episodes" not in item and "attribution" not in item

    started = svc.profile_payload(await profile(FakeAdapter(facts=[
        fact("f1", "likes tea", valid_at=D1, invalid_at=None, created_at=D3),
        fact("f2", "likes jam", valid_at=D2)])))
    assert "upcoming_facts" not in started
