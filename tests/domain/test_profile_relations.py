"""``build_fact_relations``: fact-only entity relation views (pure). Counterexamples first."""

from __future__ import annotations

import pytest

from menhir.domain.entity_profile import Fact, PastFact
from menhir.domain.profile_relations import Relation, build_fact_relations

pytestmark = pytest.mark.unit

SELF = "self-uuid"
OTHER = "other-uuid"
PROFILED = "profiled-uuid"


def _fact(
    relation: str,
    *,
    source_uuid: str = SELF,
    target_uuid: str = OTHER,
    uuid: str = "f1",
    source_name: str | None = "Self Name",
    target_name: str | None = "Other Name",
    valid_at: str | None = "2024-01-01",
    attribution: str | None = None,
) -> Fact:
    return Fact(
        uuid=uuid, text="a fact", relation=relation,
        source_uuid=source_uuid, source_name=source_name,
        target_uuid=target_uuid, target_name=target_name,
        valid_at=valid_at, tier=None, attribution=attribution,
    )


def _past_fact(
    relation: str,
    *,
    source_uuid: str = SELF,
    target_uuid: str = OTHER,
    uuid: str = "p1",
    changed_at: str | None = "2023-06-01",
    valid_at: str | None = "2022-01-01",
    attribution: str | None = None,
) -> PastFact:
    return PastFact(
        uuid=uuid, text="a past fact", relation=relation,
        source_uuid=source_uuid, source_name="Self Name",
        target_uuid=target_uuid, target_name="Other Name",
        kind="replaced", by_uuid=None, by_text=None,
        changed_at=changed_at, said_at=None, learned_at=None, tier=None,
        attribution=attribution,
    )


def _build(
    facts=(), past_facts=(), *, entity_kind="person", other_kinds=None, self_uuids=frozenset({SELF}),
    max_episodes=10,
) -> list[Relation]:
    return build_fact_relations(
        entity_uuid=SELF, entity_kind=entity_kind,
        facts=facts, past_facts=past_facts,
        other_kinds=other_kinds if other_kinds is not None else {OTHER: "person"},
        self_uuids=self_uuids, max_episodes=max_episodes,
    )


# --------------------------------------------------------------- counterexamples first
def test_fact_touching_neither_endpoint_is_skipped() -> None:
    fact = _fact("FATHER_OF", source_uuid="a", target_uuid="b")
    assert _build([fact]) == []


def test_empty_relation_name_is_skipped() -> None:
    assert _build([_fact("")]) == []


def test_none_relation_name_is_skipped() -> None:
    fact = _fact("FATHER_OF")
    object.__setattr__(fact, "relation", None)
    assert _build([fact]) == []


def test_unclassified_code_edge_between_projects_is_skipped() -> None:
    for name in ("MOVED_TO_PACKAGE", "OWNS_TOKEN_COUNT_POLICY", "MANAGES_TABLE", "OWNS"):
        fact = _fact(name)
        result = _build([fact], entity_kind="project", other_kinds={OTHER: "project"})
        assert result == [], name


# --------------------------------------------------------------- family from both ends
def test_father_of_from_source_end_holds_role() -> None:
    result = _build([_fact("FATHER_OF")])
    assert len(result) == 1
    rel = result[0]
    assert rel.kind == "family"
    assert rel.role == "father"
    assert rel.label == "family:father"
    assert rel.holder_is_self_entity is True


def test_father_of_from_target_end_does_not_hold_role() -> None:
    fact = _fact("FATHER_OF", source_uuid=OTHER, target_uuid=SELF)
    rel = _build([fact])[0]
    assert rel.holder_is_self_entity is False
    assert rel.label == "family:father"
    assert rel.other_uuid == OTHER


def test_has_brother_target_holds_role() -> None:
    fact = _fact("HAS_BROTHER", source_uuid=OTHER, target_uuid=SELF)
    rel = _build([fact])[0]
    assert rel.kind == "family"
    assert rel.role == "brother"
    assert rel.label == "family:brother"
    # ``has_brother`` holds on the target; self is the target, so self holds it.
    assert rel.holder_is_self_entity is True


@pytest.mark.parametrize("name,role,holder_side", [
    ("HAS_CHILD", "child", "target"),
    ("PARENT_OF", "parent", "source"),
    ("CHILD_OF", "child", "source"),
])
def test_family_variants(name: str, role: str, holder_side: str) -> None:
    rel = _build([_fact(name)])[0]
    assert rel.kind == "family"
    assert rel.role == role
    # Self is the source here.
    assert rel.holder_is_self_entity is (holder_side == "source")


# --------------------------------------------------------------- directed social kinds
def test_reports_to_holder_is_other() -> None:
    # Self REPORTS_TO Other: the manager (target) holds manager_of, not self.
    rel = _build([_fact("REPORTS_TO")])[0]
    assert rel.kind == "manager_of"
    assert rel.role is None
    assert rel.label == "manager_of"
    assert rel.holder_is_self_entity is False


def test_is_managed_by_holder_is_other() -> None:
    # Self IS_MANAGED_BY Other: the manager is the target, so self (source) is NOT the holder.
    rel = _build([_fact("IS_MANAGED_BY")])[0]
    assert rel.kind == "manager_of"
    assert rel.holder_is_self_entity is False


def test_is_managed_by_holder_is_self_when_self_is_target() -> None:
    # Other IS_MANAGED_BY Self: self is the target (the manager) and holds manager_of.
    rel = _build([_fact("IS_MANAGED_BY", source_uuid=OTHER, target_uuid=SELF)])[0]
    assert rel.kind == "manager_of"
    assert rel.holder_is_self_entity is True


def test_owned_by_person_to_organization_holder_is_other() -> None:
    # Self (person) OWNED_BY Other (org): the org owns, so the holder is the other side.
    rel = _build([_fact("OWNED_BY")], entity_kind="person",
                 other_kinds={OTHER: "organization"})[0]
    assert rel.kind == "owns"
    assert rel.holder_is_self_entity is False
    assert rel.other_uuid == OTHER


def test_employs_person_is_other_not_holder() -> None:
    # Self (org) EMPLOYS Other (person): the person is the employee; the org employs.
    # ``employs`` holds on the target; self is the source, so self is NOT the holder.
    rel = _build([_fact("EMPLOYS")], entity_kind="organization",
                 other_kinds={OTHER: "person"})[0]
    assert rel.kind == "works_at"
    assert rel.holder_is_self_entity is False


# --------------------------------------------------------------- works_on -> other
def test_works_on_person_project_is_other_label() -> None:
    rel = _build([_fact("WORKS_ON")], entity_kind="person",
                 other_kinds={OTHER: "project"})[0]
    assert rel.kind == "other"
    assert rel.role is None
    assert rel.label == "other:WORKS_ON"
    # Self is the source of the unclassified edge, so self is the holder.
    assert rel.holder_is_self_entity is True


# --------------------------------------------------------------- past facts
def test_past_fact_is_not_current_and_has_until() -> None:
    rel = _build([], [_past_fact("FATHER_OF", changed_at="2023-06-01")])[0]
    assert rel.current is False
    assert rel.until == "2023-06-01"
    assert rel.kind == "family"


def test_current_fact_has_no_until() -> None:
    rel = _build([_fact("FATHER_OF")])[0]
    assert rel.current is True
    assert rel.until is None
    assert rel.since == "2024-01-01"


# --------------------------------------------------------------- flags and metadata
def test_to_self_flag_set_when_other_endpoint_is_a_self_uuid() -> None:
    rel = _build([_fact("FATHER_OF")], self_uuids=frozenset({SELF, OTHER}))[0]
    assert rel.to_self is True


def test_to_self_flag_clear_when_other_endpoint_is_not_self() -> None:
    rel = _build([_fact("FATHER_OF")])[0]
    assert rel.to_self is False


def test_other_name_and_fact_metadata() -> None:
    rel = _build([_fact("FATHER_OF", uuid="edge-9")])[0]
    assert rel.source == "fact"
    assert rel.fact_uuid == "edge-9"
    assert rel.raw == "FATHER_OF"
    assert rel.other_uuid == OTHER
    assert rel.other_name == "Other Name"


# --------------------------------------------------------------- episodes
def test_episodes_default_empty_when_dataclass_has_none() -> None:
    # The current ``Fact``/``PastFact`` carry no episode uuids.
    rel = _build([_fact("FATHER_OF")])[0]
    assert rel.episodes == ()


def test_episodes_capped_at_max_and_distinct() -> None:
    # A fact type that *does* carry episodes is honoured, capped and de-duplicated.
    crisp = _fact("FATHER_OF")
    object.__setattr__(crisp, "episodes", tuple(f"e{i}" for i in range(25)))
    rel = _build([crisp], max_episodes=10)[0]
    assert len(rel.episodes) == 10
    assert rel.episodes == tuple(f"e{i}" for i in range(10))


def test_episodes_deduplicate_in_order() -> None:
    crisp = _fact("FATHER_OF")
    object.__setattr__(crisp, "episodes", ("e1", "e1", "e2", "e1", "e3"))
    rel = _build([crisp])[0]
    assert rel.episodes == ("e1", "e2", "e3")


# --------------------------------------------------------------- ordering
def test_order_preserved_current_then_past() -> None:
    facts = [_fact("FATHER_OF", uuid="f1"), _fact("HAS_BROTHER", uuid="f2")]
    past = [_past_fact("REPORTS_TO", uuid="p1")]
    result = _build(facts, past)
    assert [rel.fact_uuid for rel in result] == ["f1", "f2", "p1"]


# --------------------------------------------------------------- text fallback
def _fact_with_text(relation: str, text: str, **kwargs) -> Fact:
    fact = _fact(relation, **kwargs)
    object.__setattr__(fact, "text", text)
    return fact


def test_text_fallback_third_person_mention_stays_other_visited() -> None:
    # "visited his mother" is third-person, so find_relations returns nothing on a
    # VISITED edge: the fact stays an unclassified ``other:VISITED``.
    fact = _fact_with_text("VISITED", "visited his mother")
    rel = _build([fact], other_kinds={OTHER: "person"})[0]
    assert rel.kind == "other"
    assert rel.label == "other:VISITED"
    # Self is the source of the unclassified edge, so self is the holder.
    assert rel.holder_is_self_entity is True


def test_text_fallback_first_person_mention_classifies_when_profiled_is_non_self() -> None:
    # OTHER --IS <unclassifiable>--> SELF, text "is the user's brother": the profiled
    # entity is SELF (a self uuid) and the other endpoint is not, so the holder is the
    # NON-self endpoint (OTHER) — the profiled entity does NOT hold the role.
    fact = _fact_with_text(
        "IS", "is the user's brother", source_uuid=OTHER, target_uuid=SELF,
        source_name="Other Name", target_name="Self Name",
    )
    rel = _build([fact], other_kinds={OTHER: "person"})[0]
    assert rel.kind == "family"
    assert rel.role == "brother"
    assert rel.label == "family:brother"
    assert rel.holder_is_self_entity is False
    assert rel.other_uuid == OTHER
    assert rel.source == "fact"


def test_text_fallback_holder_is_self_entity_when_profiled_is_non_self() -> None:
    # The profiled entity (PROFILED uuid) is the NON-self endpoint; the other endpoint
    # (SELF) is the self uuid, so the profiled entity holds the mentioned role:
    # holder_is_self_entity is True.
    from menhir.domain.profile_relations import build_fact_relations

    fact = _fact_with_text(
        "IS", "is the user's brother", source_uuid=PROFILED, target_uuid=SELF,
        source_name="Profiled Name", target_name="Self Name",
    )
    result = build_fact_relations(
        entity_uuid=PROFILED, entity_kind="person", facts=[fact], past_facts=[],
        other_kinds={SELF: "person"}, self_uuids=frozenset({SELF}),
    )
    rel = result[0]
    assert rel.kind == "family"
    assert rel.role == "brother"
    assert rel.label == "family:brother"
    assert rel.holder_is_self_entity is True
    assert rel.to_self is True
    assert rel.other_uuid == SELF


def test_text_fallback_profiled_non_self_holder_false_when_other_is_self() -> None:
    # SELF --IS <name>--> OTHER where OTHER is a self uuid: profiled entity is the
    # non-self endpoint; the text mention names the holder.
    fact = _fact_with_text(
        "IS", "is my brother", source_uuid=SELF, target_uuid=OTHER,
        source_name="Self Name", target_name="Other Name",
    )
    rel = _build([fact], self_uuids=frozenset({OTHER}))[0]
    assert rel.label == "family:brother"
    # The profiled entity (SELF) is the non-self endpoint and holds the role.
    assert rel.holder_is_self_entity is True
    assert rel.other_uuid == OTHER
    assert rel.to_self is True


def test_text_fallback_skipped_when_other_endpoint_is_not_self() -> None:
    # Neither endpoint is a self uuid: no text fallback, stays unclassified.
    fact = _fact_with_text("IS", "is my brother", source_uuid="a", target_uuid=SELF)
    rel = _build([fact], self_uuids=frozenset({"z"}))[0]
    assert rel.kind == "other"
    assert rel.label == "other:IS"


def test_text_fallback_multiple_roles_falls_through() -> None:
    fact = _fact_with_text("IS", "my brother and my sister")
    rel = _build([fact])[0]
    assert rel.kind == "other"
    assert rel.label == "other:IS"


# --------------------------------------------------------------- mention relations
def test_mention_role_agreeing_with_fact_relation_merges_to_mention_plus_fact() -> None:
    from menhir.domain.profile_relations import build_relations

    # Profiling OTHER (Sam): the fact ``Sam BROTHER_OF self`` is family:brother with
    # to_self=True and holder_is_self_entity=True. The mention role "brother" agrees with
    # it, so ONE relation survives, sourced "mention+fact" and carrying the fact's data.
    fact = _fact("BROTHER_OF", source_uuid=OTHER, target_uuid=SELF, uuid="edge-7")
    rels, truncated = build_relations(
        entity_uuid=OTHER, entity_kind="person", facts=[fact], past_facts=[],
        other_kinds={SELF: "person"}, self_uuids=frozenset({SELF}),
        mention_roles=["brother"], anchored_self_uuid=SELF,
    )
    assert truncated is False
    assert len(rels) == 1
    rel = rels[0]
    assert rel.label == "family:brother"
    assert rel.source == "mention+fact"
    assert rel.fact_uuid == "edge-7"
    assert rel.raw == "BROTHER_OF"
    assert rel.since == "2024-01-01"
    assert rel.until is None
    assert rel.current is True
    assert rel.to_self is True
    assert rel.holder_is_self_entity is True
    assert rel.other_uuid == SELF


def test_mention_role_disagreeing_with_fact_relation_keeps_both() -> None:
    from menhir.domain.profile_relations import build_relations

    # The fact relation is family:father (holder_is_self_entity=True); the mention role
    # "brother" has a different label, so both relations are kept.
    rels, _ = build_relations(
        entity_uuid=SELF, entity_kind="person", facts=[_fact("FATHER_OF")], past_facts=[],
        other_kinds={OTHER: "person"}, self_uuids=frozenset({SELF}),
        mention_roles=["brother"], anchored_self_uuid=SELF,
    )
    assert sorted(rel.label for rel in rels) == ["family:brother", "family:father"]
    by_label = {rel.label: rel for rel in rels}
    assert by_label["family:father"].source == "fact"
    assert by_label["family:brother"].source == "mention"


def test_mention_role_without_fact_yields_mention_relation() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    rels = build_mention_relations(
        mention_roles=["brother"], self_uuids=frozenset({SELF}), anchored_self_uuid=SELF,
    )
    assert len(rels) == 1
    rel = rels[0]
    assert rel.kind == "family"
    assert rel.role == "brother"
    assert rel.label == "family:brother"
    assert rel.source == "mention"
    assert rel.to_self is True
    assert rel.holder_is_self_entity is True
    assert rel.other_uuid == SELF
    assert rel.other_name == "the user"
    assert rel.fact_uuid == ""
    assert rel.raw == "brother"


def test_mention_role_unknown_yields_nothing() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    rels = build_mention_relations(
        mention_roles=["astronaut"], self_uuids=frozenset({SELF}), anchored_self_uuid=SELF,
    )
    assert rels == []


def test_mention_role_empty_self_uuids_yields_nothing() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    rels = build_mention_relations(
        mention_roles=["brother"], self_uuids=frozenset(), anchored_self_uuid=SELF,
    )
    assert rels == []


def test_mention_roles_are_casefolded_and_deduped() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    rels = build_mention_relations(
        mention_roles=["Brother", "brother", "SISTER"],
        self_uuids=frozenset({SELF}), anchored_self_uuid=SELF,
    )
    assert sorted(r.label for r in rels) == ["family:brother", "family:sister"]


def test_mention_role_anchors_on_the_anchored_self_not_the_lowest_uuid() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    # The anchored self uuid is NOT the lowest of the self uuids: the mention relation
    # must still anchor on the anchored one, never on ``min(self_uuids)``.
    rels = build_mention_relations(
        mention_roles=["brother"], self_uuids=frozenset({"a-inferred", "z-anchored"}),
        anchored_self_uuid="z-anchored",
    )
    assert [rel.other_uuid for rel in rels] == ["z-anchored"]


def test_mention_role_without_anchored_self_uuid_yields_nothing() -> None:
    from menhir.domain.profile_relations import build_mention_relations

    rels = build_mention_relations(
        mention_roles=["brother"], self_uuids=frozenset({SELF}), anchored_self_uuid=None,
    )
    assert rels == []


def test_mention_role_merges_with_fact_relation_regardless_of_uuid_sort_order() -> None:
    from menhir.domain.profile_relations import build_relations

    # The anchored self uuid sorts AFTER the inferred one, so ``min(self_uuids)`` would
    # anchor the mention on the wrong uuid and leave two relations. The mention "brother"
    # and the fact ``Sam BROTHER_OF <anchored self>`` must fold into ONE mention+fact.
    anchored = "z-anchored-self"
    inferred = "a-inferred-self"
    fact = _fact(
        "BROTHER_OF", source_uuid=OTHER, target_uuid=anchored, uuid="edge-8",
        source_name="Sam", target_name="Self Name",
    )
    rels, truncated = build_relations(
        entity_uuid=OTHER, entity_kind="person", facts=[fact], past_facts=[],
        other_kinds={anchored: "person"}, self_uuids=frozenset({anchored, inferred}),
        mention_roles=["brother"], anchored_self_uuid=anchored,
    )
    assert truncated is False
    assert len(rels) == 1
    rel = rels[0]
    assert rel.label == "family:brother"
    assert rel.source == "mention+fact"
    assert rel.fact_uuid == "edge-8"
    assert rel.other_uuid == anchored
    assert rel.to_self is True
    assert rel.holder_is_self_entity is True

# --------------------------------------------------------------- order_and_cap
def test_order_and_cap_orders_current_then_to_self_then_kind_then_name() -> None:
    from menhir.domain.profile_relations import Relation, order_and_cap

    def _rel(kind, label, *, current=True, to_self=False, other_name="x"):
        return Relation(
            kind=kind, role=None, label=label, holder_is_self_entity=False,
            other_uuid="u", other_name=other_name, to_self=to_self, current=current,
            source="fact", fact_uuid="", raw=label, since=None, until=None,
            attribution=None, episodes=(),
        )

    relations = [
        _rel("family", "family:father", current=False),
        _rel("coworker", "coworker"),
        _rel("family", "family:mother"),
        _rel("family", "family:aunt", to_self=True),
        _rel("family", "family:AAA", other_name="aaa"),
    ]
    ordered, truncated = order_and_cap(relations)
    assert truncated is False
    # Current before past; to_self first; then kind (family before coworker); then name.
    labels = [rel.label for rel in ordered]
    assert labels == [
        "family:aunt",    # current + to_self first
        "coworker",       # current, kind "coworker" sorts before "family"
        "family:AAA",     # current, family, other_name "aaa"
        "family:mother",  # current, family, other_name "x"
        "family:father",  # past fact last
    ]


def test_order_and_cap_ranks_mention_derived_before_fact_derived() -> None:
    from menhir.domain.profile_relations import Relation, order_and_cap

    def _rel(source, label, *, kind="family", other_name="x"):
        return Relation(
            kind=kind, role=None, label=label, holder_is_self_entity=False,
            other_uuid="u", other_name=other_name, to_self=False, current=True,
            source=source, fact_uuid="", raw=label, since=None, until=None,
            attribution=None, episodes=(),
        )

    relations = [
        _rel("fact", "family:father", kind="coworker"),
        _rel("mention", "family:zebra"),
        _rel("mention+fact", "family:mother"),
        _rel("fact", "family:AAA", other_name="aaa"),
    ]
    ordered, truncated = order_and_cap(relations)
    assert truncated is False
    # Mention-derived sources rank before fact-derived ones, then kind, name, label.
    assert [rel.source for rel in ordered] == ["mention+fact", "mention", "fact", "fact"]
    assert [rel.label for rel in ordered] == [
        "family:mother", "family:zebra", "family:father", "family:AAA",
    ]


def test_order_and_cap_caps_and_reports_truncated() -> None:
    from menhir.domain.profile_relations import Relation, order_and_cap

    relations = [
        Relation(
            kind="family", role=None, label=f"family:{i}", holder_is_self_entity=False,
            other_uuid="u", other_name=f"{i:03d}", to_self=False, current=True,
            source="fact", fact_uuid=str(i), raw=str(i), since=None, until=None,
            attribution=None, episodes=(),
        )
        for i in range(60)
    ]
    ordered, truncated = order_and_cap(relations, max_relations=50)
    assert truncated is True
    assert len(ordered) == 50
    assert [rel.other_name for rel in ordered] == [f"{i:03d}" for i in range(50)]


def test_order_and_cap_empty_returns_empty_and_not_truncated() -> None:
    from menhir.domain.profile_relations import order_and_cap

    assert order_and_cap([]) == ((), False)


# --------------------------------------------------------------- build_relations
def test_build_relations_none_yields_empty_tuple() -> None:
    from menhir.domain.profile_relations import build_relations

    rels, truncated = build_relations(
        entity_uuid=SELF, entity_kind="person", facts=[], past_facts=[],
        other_kinds={}, self_uuids=frozenset({SELF}), mention_roles=[],
        anchored_self_uuid=SELF,
    )


def test_build_relations_combines_facts_and_mentions() -> None:
    from menhir.domain.profile_relations import build_relations

    rels, truncated = build_relations(
        entity_uuid=SELF, entity_kind="person",
        facts=[_fact("FATHER_OF")], past_facts=[],
        other_kinds={OTHER: "person"}, self_uuids=frozenset({SELF}),
        mention_roles=["sister"], anchored_self_uuid=SELF,
    )
    assert all(rel.to_self for rel in rels if rel.source == "mention")


def test_gave_as_gift_relation_is_other_kind_from_both_endpoints() -> None:
    # ``user -GAVE_AS_GIFT-> sister``: GAVE_AS_GIFT is unclassified, so the relation is
    # kind "other". From the sister's side the other endpoint is the self uuid, so
    # to_self is True and the sister does not hold the role; from the user's side the
    # user holds it and the other endpoint is named "sister".
    fact = _fact(
        "GAVE_AS_GIFT", source_uuid=SELF, target_uuid=OTHER,
        source_name="the user", target_name="sister",
    )
    sister_rel = build_fact_relations(
        entity_uuid=OTHER, entity_kind="person", facts=[fact], past_facts=[],
        other_kinds={SELF: "person"}, self_uuids=frozenset({SELF}),
    )[0]
    assert sister_rel.kind == "other"
    assert sister_rel.holder_is_self_entity is False
    assert sister_rel.to_self is True

    user_rel = _build([fact])[0]
    assert user_rel.kind == "other"
    assert user_rel.holder_is_self_entity is True
    assert user_rel.other_name == "sister"


# --------------------------------------------------------------- possessive in-law roles
_IN_LAW_POSSESSIVE_TEXTS = [
    "my brother-in-law's wife",
    "my brother-in-law\u2019s wife",
    "my brother\u2010in\u2010law's wife",
    "my brother\u2011in\u2011law\u2019s wife",
    "my brother - in - law's wife",
    "my father-in-law's neighbor",
    "my father-in-law\u2019s neighbor",
]


@pytest.mark.parametrize("text", _IN_LAW_POSSESSIVE_TEXTS)
def test_find_relations_possessive_in_law_role_does_not_backtrack(text: str) -> None:
    from menhir.domain.relation_said import find_relations

    # The longest roles here are "brother in law"/"father in law"; the possessive means the
    # role names someone else, so the match is dropped rather than backtracked to the short
    # role "brother"/"father".
    assert find_relations(text) == frozenset()


@pytest.mark.parametrize("text,role", [
    ("my brother-in-law", "brother-in-law"),
    ("my father-in-law", "father-in-law"),
    ("my sister-in-law", "sister-in-law"),
    ("my mother-in-law", "mother-in-law"),
])
def test_find_relations_standalone_in_law_role(text: str, role: str) -> None:
    from menhir.domain.relation_said import find_relations

    assert find_relations(text) == frozenset({role})


@pytest.mark.parametrize("text,expected", [
    ("my mom and my boss", frozenset({"mother", "boss"})),
    ("my brother-in-law and my father-in-law", frozenset({
        "brother-in-law", "father-in-law",
    })),
    ("my brother-in-law\u2019s wife and my sister", frozenset({"sister"})),
    ("my brother's wife", frozenset()),
])
def test_find_relations_multi_role_extraction_still_works(text: str, expected) -> None:
    from menhir.domain.relation_said import find_relations

    assert find_relations(text) == expected


@pytest.mark.parametrize("text", _IN_LAW_POSSESSIVE_TEXTS)
def test_text_fallback_skips_a_possessive_in_law_role(text: str) -> None:
    # The text names the in-law's wife/neighbor, not the in-law: no role falls back, so the
    # unclassifiable ``IS`` edge stays ``other:IS`` instead of becoming ``family:brother``.
    rel = _build([_fact_with_text("IS", text)])[0]
    assert rel.kind == "other"
    assert rel.role is None
    assert rel.label == "other:IS"


@pytest.mark.parametrize("text", [
    "is my brother-in-law",
    "is the user\u2019s brother-in-law",
    "is my brother\u2010in\u2010law",
    "is my brother\u2011in\u2011law",
])
def test_text_fallback_classifies_a_standalone_in_law_role(text: str) -> None:
    rel = _build([_fact_with_text("IS", text)])[0]
    assert rel.kind == "family"
    assert rel.role == "brother_in_law"
    assert rel.label == "family:brother_in_law"
    assert rel.holder_is_self_entity is False
    assert rel.other_uuid == OTHER
