"""``compact_profile``: the token-bounded projection of an already-scrubbed profile.

Pure and offline. Counterexamples first: the caps, the exclusions (own name, past
relations), the ordering (``to_self`` first), and the carried flags are each named
by the test that fails if the rule is removed.
"""

from __future__ import annotations

import pytest

from menhir.domain.compact_profile import (
    MAX_COMPACT_FACTS,
    MAX_COMPACT_NAMES,
    MAX_COMPACT_RELATIONS,
    MAX_COMPACT_STATE,
    CompactFact,
    CompactRelation,
    CompactState,
    compact_payload,
    compact_profile,
)
from menhir.domain.entity_profile import (
    Dispute,
    DisputedValue,
    EndedValue,
    EntityProfile,
    Fact,
    NameCount,
    PastFact,
    ValueView,
)
from menhir.domain.profile_relations import Relation
from menhir.domain.scalar_changes import ValueChange

pytestmark = pytest.mark.unit

D1 = "2026-01-01T00:00:00+00:00"
D2 = "2026-01-02T00:00:00+00:00"


def _name(name: str, count: int) -> NameCount:
    return NameCount(name=name, count=count)


def _relation(label: str, *, to_self: bool, current: bool = True, other: str = "Other") -> Relation:
    return Relation(
        kind=label, role=None, label=label, holder_is_self_entity=False,
        other_uuid="other-1", other_name=other, to_self=to_self, current=current,
        source="fact", fact_uuid="edge-1", raw=label, since=D1, until=None,
        attribution=None, episodes=(),
    )


def _past_fact(uuid: str, text: str) -> PastFact:
    return PastFact(
        uuid=uuid, text=text, relation="KNOWS", source_uuid="ent-1", source_name="Rachel",
        target_uuid="ent-9", target_name="Bob", kind="replaced", by_uuid="f1", by_text="new",
        changed_at=D2, said_at=None, learned_at=D2, tier=None,
    )


def _fact(uuid: str, text: str, *, replaces=(), disputed: bool = False) -> Fact:
    return Fact(
        uuid=uuid, text=text, relation="KNOWS", source_uuid="ent-1", source_name="Rachel",
        target_uuid="ent-9", target_name="Bob", valid_at=D1, tier=None,
        disputed=disputed, replaces=tuple(replaces),
    )


def _change(kind: str, changed_at: str | None) -> ValueChange:
    return ValueChange(kind=kind, previous_value="old", changed_at=changed_at,
                       said_at=None, learned_at=D2, assertion_id="a1")


def _value(attribute: str, value, *, changes=()) -> ValueView:
    return ValueView(
        attribute=attribute, scope="", value_kind="status", unit="", value=value,
        since=D1, evidence_tier="user", basis="stated", tier=None, changes=tuple(changes),
    )


def _profile(**over) -> EntityProfile:
    base = dict(uuid="ent-1", name="Rachel", kind="person")
    base.update(over)
    return EntityProfile(**base)


# --------------------------------------------------------------- names

def test_names_cap_is_three_and_excludes_own_name() -> None:
    profile = _profile(names=(
        _name("Rach", 9), _name("Rachel", 8), _name("Ray", 7), _name("Rachael", 6),
        _name("R.", 5),
    ))
    result = compact_profile(profile)
    # Rachel (own name) is dropped; the next three by count follow in profile order.
    assert result.names == ("Rach", "Ray", "Rachael")
    assert len(result.names) == MAX_COMPACT_NAMES


def test_names_fewer_than_cap_are_all_kept() -> None:
    profile = _profile(names=(_name("Rach", 2),))
    assert compact_profile(profile).names == ("Rach",)


# --------------------------------------------------------------- relations

def test_only_current_relations_are_kept() -> None:
    profile = _profile(relations=(
        _relation("family:father", to_self=False, current=True),
        _relation("family:brother", to_self=False, current=False),
    ))
    assert [r.label for r in compact_profile(profile).relations] == ["family:father"]


def test_relations_cap_is_five() -> None:
    profile = _profile(relations=tuple(
        _relation(f"rel-{i}", to_self=False) for i in range(8)))
    assert len(compact_profile(profile).relations) == MAX_COMPACT_RELATIONS


def test_to_self_relations_come_first_stably() -> None:
    profile = _profile(relations=(
        _relation("a", to_self=False),
        _relation("b", to_self=True),
        _relation("c", to_self=False),
        _relation("d", to_self=True),
    ))
    result = compact_profile(profile)
    assert [r.label for r in result.relations] == ["b", "d", "a", "c"]
    assert all(r.to_self for r in result.relations[:2])


def test_relation_fields_are_flattened() -> None:
    profile = _profile(relations=(_relation("family:father", to_self=True, other="Sam"),))
    (relation,) = compact_profile(profile).relations
    assert relation == CompactRelation(
        kind="family:father", label="family:father", other_name="Sam", to_self=True,
        holder_is_self_entity=False)


# --------------------------------------------------------------- state

def test_state_cap_is_five_and_carries_latest_change() -> None:
    values = tuple(
        _value(f"attr-{i}", f"v{i}", changes=[_change("changed", D2), _change("changed", D1)])
        for i in range(7)
    )
    result = compact_profile(_profile(values=values))
    assert len(result.state) == MAX_COMPACT_STATE
    assert result.state[0] == CompactState(
        attribute="attr-0", value="v0", change_kind="changed", changed_at=D2,
        previous_value="old")


def test_state_without_changes_has_no_change_kind_or_date() -> None:
    result = compact_profile(_profile(values=(_value("mood", "calm"),)))
    assert result.state[0] == CompactState(
        attribute="mood", value="calm", change_kind=None, changed_at=None)


# --------------------------------------------------------------- facts

def test_facts_cap_is_three_and_only_replacing_facts() -> None:
    profile = _profile(facts=(
        _fact("f1", "new1", replaces=[_past_fact("p1", "old1")]),
        _fact("f2", "plain"),  # replaced nothing: excluded
        _fact("f3", "new3", replaces=[_past_fact("p3", "old3")]),
        _fact("f4", "new4", replaces=[_past_fact("p4", "old4")]),
        _fact("f5", "new5", replaces=[_past_fact("p5", "old5")]),
    ))
    result = compact_profile(profile)
    assert len(result.facts) == MAX_COMPACT_FACTS
    assert result.facts == (
        CompactFact(text="new1", replaced_text="old1"),
        CompactFact(text="new3", replaced_text="old3"),
        CompactFact(text="new4", replaced_text="old4"),
    )


def test_no_replacing_facts_means_empty_facts() -> None:
    profile = _profile(facts=(_fact("f1", "plain"), _fact("f2", "also plain")))
    assert compact_profile(profile).facts == ()


# --------------------------------------------------------------- flags

def test_disputed_flag_from_a_disputed_fact() -> None:
    profile = _profile(facts=(_fact("f1", "x", disputed=True),))
    assert compact_profile(profile).disputed is True


def test_disputed_flag_from_a_disputed_value_or_dispute() -> None:
    with_value = _profile(disputed_values=(
        DisputedValue(attribute="job", scope="", value_kind="status", unit="",
                      values=("x", "y"), tier=None),))
    assert compact_profile(with_value).disputed is True
    with_dispute = _profile(disputed_facts=(
        Dispute(kept_uuid="f1", kept_text="a", cause_uuid="f2", cause_text="b",
                kept_by="authority", tier=None),))
    assert compact_profile(with_dispute).disputed is True


def test_clean_profile_is_not_disputed() -> None:
    assert compact_profile(_profile()).disputed is False


def test_state_incomplete_is_carried() -> None:
    assert compact_profile(_profile(state_incomplete=True)).state_incomplete is True
    assert compact_profile(_profile()).state_incomplete is False


# --------------------------------------------------------------- identity of the projection

def test_projection_carries_uuid_name_kind() -> None:
    result = compact_profile(_profile(uuid="ent-7", name="Sam", kind="org"))
    assert (result.uuid, result.name, result.kind) == ("ent-7", "Sam", "org")


def test_ended_values_are_not_part_of_state() -> None:
    profile = _profile(
        values=(_value("mood", "calm"),),
        ended_values=(EndedValue(attribute="job", scope="", value_kind="status", unit="",
                                 last_value="x", ended_at=D2, tier=None),))
    assert [s.attribute for s in compact_profile(profile).state] == ["mood"]


# --------------------------------------------------------------- payload

def test_payload_renders_tuples_as_lists() -> None:
    profile = _profile(
        names=(_name("Rach", 3),),
        relations=(_relation("family:father", to_self=True, other="Sam"),),
        values=(_value("mood", "calm", changes=[_change("corrected", D2)]),),
        facts=(_fact("f1", "new", replaces=[_past_fact("p1", "old")]),),
        state_incomplete=True,
    )
    payload = compact_payload(compact_profile(profile))
    assert isinstance(payload, dict)
    assert payload["names"] == ["Rach"]
    assert payload["relations"] == [
        {"kind": "family:father", "label": "family:father", "other_name": "Sam",
         "to_self": True, "holder_is_self_entity": False}]
    assert payload["state"] == [
        {"attribute": "mood", "value": "calm", "change_kind": "corrected", "changed_at": D2,
         "previous_value": "old"}]
    assert payload["facts"] == [{"text": "new", "replaced_text": "old"}]
    assert payload["disputed"] is False
    assert payload["state_incomplete"] is True
    assert payload["uuid"] == "ent-1" and payload["kind"] == "person"


def test_payload_is_plain_json_types() -> None:
    import json

    payload = compact_payload(compact_profile(_profile(
        names=(_name("Rach", 3),),
        values=(_value("mood", "calm"),),
    )))
    # Round-trips through json, so every value is a plain builtin.
    assert json.loads(json.dumps(payload)) == payload
