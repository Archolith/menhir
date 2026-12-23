"""``classify_relation`` / ``classify_role_word``: whole-name relation classification (pure)."""

from __future__ import annotations

import pytest

from menhir.domain import relation_kinds as rk
from menhir.domain.relation_kinds import (
    RelationClass,
    classify_relation,
    classify_role_word,
)

pytestmark = pytest.mark.unit


def _cl(name: str, source: str | None, target: str | None) -> RelationClass | None:
    """Classify with keyword endpoint kinds, for terser call sites."""
    return classify_relation(name, source_kind=source, target_kind=target)


# --------------------------------------------------------------- known defect (counterexamples first)
def test_works_at_with_unknown_holder_is_none() -> None:
    # The holder side must be a KNOWN person; None (types off) must not classify.
    assert _cl("WORKS_AT", None, None) is None


def test_lives_in_with_unknown_holder_is_none() -> None:
    assert _cl("LIVES_IN", None, None) is None


def test_member_of_with_unknown_holder_is_none() -> None:
    assert _cl("MEMBER_OF", None, None) is None


@pytest.mark.parametrize("name,source,target", [
    ("WORKS_AT", None, None),
    ("WORKS_FOR", None, None),
    ("WORKS_IN", None, None),
    ("EMPLOYED_BY", None, None),
    ("EMPLOYEE_OF", None, None),
    ("LIVES_IN", None, None),
    ("LIVES_AT", None, None),
    ("RESIDES_IN", None, None),
    ("MEMBER_OF", None, None),
    ("PLAYS_FOR", None, None),
    ("BELONGS_TO", None, None),
    ("JOINED", None, None),
    ("EMPLOYS", None, None),
    ("HAS_MEMBER", None, None),
])
def test_directed_kinds_need_a_known_person_holder(name: str, source: str | None, target: str | None) -> None:
    # A directed kind cannot classify when neither endpoint is a known person.
    assert _cl(name, source, target) is None


# --------------------------------------------------------------- family
def test_father_of_source_holds() -> None:
    result = _cl("FATHER_OF", "person", "person")
    assert result == RelationClass("family", "father", "source")


def test_has_father_target_holds() -> None:
    result = _cl("HAS_FATHER", "person", "person")
    assert result == RelationClass("family", "father", "target")


def test_has_brother_target_holds() -> None:
    assert _cl("HAS_BROTHER", "person", "person") == RelationClass("family", "brother", "target")


def test_father_of_from_both_orientations_is_consistent() -> None:
    assert _cl("FATHER_OF", "person", "person") == RelationClass("family", "father", "source")
    assert _cl("HAS_FATHER", "person", "person") == RelationClass("family", "father", "target")


def test_child_of_is_role_child_holder_source() -> None:
    assert _cl("CHILD_OF", "person", "person") == RelationClass("family", "child", "source")


def test_parent_of_is_role_parent_holder_source() -> None:
    assert _cl("PARENT_OF", "person", "person") == RelationClass("family", "parent", "source")


def test_has_child_is_role_child_holder_target() -> None:
    assert _cl("HAS_CHILD", "person", "person") == RelationClass("family", "child", "target")


def test_has_parent_is_role_parent_holder_target() -> None:
    assert _cl("HAS_PARENT", "person", "person") == RelationClass("family", "parent", "target")


def test_child_organization_of_is_not_family() -> None:
    assert _cl("CHILD_ORGANIZATION_OF", "person", "organization") is None


@pytest.mark.parametrize("name", [
    "FATHER_OF", "HAS_FATHER", "BROTHER_OF", "HAS_BROTHER", "SIBLING_OF",
    "MOTHER_IN_LAW_OF", "STEPBROTHER_OF",
])
def test_family_classifies_when_both_kinds_unknown(name: str) -> None:
    assert _cl(name, None, None) is not None


@pytest.mark.parametrize("name", ["FATHER_OF", "HAS_FATHER", "BROTHER_OF", "HAS_CHILD"])
def test_known_non_person_kind_blocks_family(name: str) -> None:
    # Any known non-person endpoint kind disables family forms.
    assert _cl(name, "organization", "person") is None
    assert _cl(name, "person", "organization") is None
    assert _cl(name, "organization", "organization") is None


# --------------------------------------------------------------- partner
def test_married_to_is_partner_source() -> None:
    assert _cl("MARRIED_TO", "person", "person") == RelationClass("partner", "married_to", "source")


def test_wife_of_role_word_source() -> None:
    assert _cl("WIFE_OF", "person", "person") == RelationClass("partner", "wife", "source")


def test_has_wife_target() -> None:
    assert _cl("HAS_WIFE", "person", "person") == RelationClass("partner", "wife", "target")


def test_has_husband_target() -> None:
    assert _cl("HAS_HUSBAND", "person", "person") == RelationClass("partner", "husband", "target")


def test_dating_is_partner_source() -> None:
    assert _cl("DATING", "person", "person") == RelationClass("partner", "dating", "source")


def test_fiance_of_is_partner_role_fiance_source() -> None:
    # ``fiance_of`` folds to the canonical partner role ``fiance`` (as ``classify_role_word`` does).
    assert _cl("FIANCE_OF", "person", "person") == RelationClass("partner", "fiance", "source")


def test_fiancee_of_is_partner_role_fiance_source() -> None:
    # ``fiancee_of`` folds to the same canonical partner role ``fiance``.
    assert _cl("FIANCEE_OF", "person", "person") == RelationClass("partner", "fiance", "source")

@pytest.mark.parametrize("name,source,target", [
    ("MARRIED_TO", "organization", "person"),
    ("WIFE_OF", "person", "organization"),
])
def test_known_non_person_kind_blocks_partner(name: str, source: str | None, target: str | None) -> None:
    assert _cl(name, source, target) is None


# --------------------------------------------------------------- friend
def test_friend_of_source() -> None:
    assert _cl("FRIEND_OF", "person", "person") == RelationClass("friend", None, "source")


def test_friends_with_source() -> None:
    assert _cl("FRIENDS_WITH", "person", "person") == RelationClass("friend", None, "source")


def test_best_friend_of_source() -> None:
    assert _cl("BEST_FRIEND_OF", "person", "person") == RelationClass("friend", None, "source")


def test_has_friend_target() -> None:
    assert _cl("HAS_FRIEND", "person", "person") == RelationClass("friend", None, "target")


def test_friend_unknown_kinds_classifies() -> None:
    assert _cl("FRIEND_OF", None, None) == RelationClass("friend", None, "source")


def test_known_non_person_kind_blocks_friend() -> None:
    assert _cl("FRIEND_OF", "organization", "person") is None


# --------------------------------------------------------------- coworker
def test_works_with_is_coworker_source() -> None:
    assert _cl("WORKS_WITH", "person", "person") == RelationClass("coworker", None, "source")


def test_colleague_of_is_coworker_source() -> None:
    assert _cl("COLLEAGUE_OF", "person", "person") == RelationClass("coworker", None, "source")


def test_teammate_of_is_coworker_source() -> None:
    assert _cl("TEAMMATE_OF", "person", "person") == RelationClass("coworker", None, "source")


def test_business_partner_of_is_coworker_not_partner() -> None:
    assert _cl("BUSINESS_PARTNER_OF", "person", "person") == RelationClass("coworker", None, "source")


def test_coworker_unknown_kinds_classifies() -> None:
    assert _cl("COWORKER_OF", None, None) == RelationClass("coworker", None, "source")


# --------------------------------------------------------------- manager_of
def test_manages_is_manager_of_source() -> None:
    assert _cl("MANAGES", "person", "person") == RelationClass("manager_of", None, "source")


def test_manager_of_is_source() -> None:
    assert _cl("MANAGER_OF", "person", "person") == RelationClass("manager_of", None, "source")


def test_supervises_is_source() -> None:
    assert _cl("SUPERVISES", "person", "person") == RelationClass("manager_of", None, "source")


def test_boss_of_is_source() -> None:
    assert _cl("BOSS_OF", "person", "person") == RelationClass("manager_of", None, "source")


def test_reports_to_is_target() -> None:
    assert _cl("REPORTS_TO", "person", "person") == RelationClass("manager_of", None, "target")


def test_is_managed_by_is_target() -> None:
    assert _cl("IS_MANAGED_BY", "person", "person") == RelationClass("manager_of", None, "target")


def test_manager_unknown_kinds_classifies() -> None:
    assert _cl("MANAGES", None, None) == RelationClass("manager_of", None, "source")


# --------------------------------------------------------------- works_at
def test_works_at_person_to_organization_source() -> None:
    assert _cl("WORKS_AT", "person", "organization") == RelationClass("works_at", None, "source")


def test_works_at_person_to_unknown_source() -> None:
    assert _cl("WORKS_AT", "person", None) == RelationClass("works_at", None, "source")


def test_employed_by_person_to_organization_source() -> None:
    assert _cl("EMPLOYED_BY", "person", "organization") == RelationClass("works_at", None, "source")


def test_employs_organization_to_person_target() -> None:
    assert _cl("EMPLOYS", "organization", "person") == RelationClass("works_at", None, "target")


def test_employs_requires_target_person() -> None:
    # ``employs`` is held by the target, so the TARGET must be a known person.
    assert _cl("EMPLOYS", "organization", None) is None
    assert _cl("EMPLOYS", None, None) is None


def test_works_at_requires_source_person() -> None:
    # ``works_at`` is held by the source, so the SOURCE must be a known person.
    assert _cl("WORKS_AT", None, "organization") is None
    assert _cl("WORKS_AT", "organization", "organization") is None


def test_works_on_is_none() -> None:
    assert _cl("WORKS_ON", "person", "project") is None
    assert _cl("WORKS_ON", None, None) is None


# --------------------------------------------------------------- lives_in
def test_lives_in_person_to_place_source() -> None:
    assert _cl("LIVES_IN", "person", "place") == RelationClass("lives_in", None, "source")


def test_lives_in_person_to_unknown_source() -> None:
    assert _cl("LIVES_IN", "person", None) == RelationClass("lives_in", None, "source")


def test_resides_at_person_to_place_source() -> None:
    assert _cl("RESIDES_AT", "person", "place") == RelationClass("lives_in", None, "source")


def test_moved_to_person_to_place_is_lives_in() -> None:
    assert _cl("MOVED_TO", "person", "place") == RelationClass("lives_in", None, "source")


@pytest.mark.parametrize("source,target", [
    ("person", "organization"),
    ("person", None),
    (None, "place"),
    ("organization", "place"),
    (None, None),
])
def test_moved_to_requires_person_to_place(source: str | None, target: str | None) -> None:
    assert _cl("MOVED_TO", source, target) is None


def test_lives_in_non_place_target_is_none() -> None:
    assert _cl("LIVES_IN", "person", "organization") is None


# --------------------------------------------------------------- member_of
def test_member_of_person_to_organization_source() -> None:
    assert _cl("MEMBER_OF", "person", "organization") == RelationClass("member_of", None, "source")


def test_member_of_person_to_project_source() -> None:
    assert _cl("MEMBER_OF", "person", "project") == RelationClass("member_of", None, "source")


def test_member_of_person_to_unknown_source() -> None:
    assert _cl("MEMBER_OF", "person", None) == RelationClass("member_of", None, "source")


def test_plays_for_person_to_organization_source() -> None:
    assert _cl("PLAYS_FOR", "person", "organization") == RelationClass("member_of", None, "source")


def test_belongs_to_person_to_organization_source() -> None:
    assert _cl("BELONGS_TO", "person", "organization") == RelationClass("member_of", None, "source")


def test_belongs_to_requires_source_person() -> None:
    # ``belongs_to`` only classifies when the source kind is a known person.
    assert _cl("BELONGS_TO", None, "organization") is None
    assert _cl("BELONGS_TO", None, None) is None


def test_joined_is_person_to_organization() -> None:
    assert _cl("JOINED", "person", "organization") == RelationClass("member_of", None, "source")


def test_joined_requires_organization_target() -> None:
    assert _cl("JOINED", "person", None) is None
    assert _cl("JOINED", "person", "project") is None


def test_has_member_organization_to_person_target() -> None:
    assert _cl("HAS_MEMBER", "organization", "person") == RelationClass("member_of", None, "target")


def test_has_member_requires_target_person() -> None:
    assert _cl("HAS_MEMBER", "organization", None) is None
    assert _cl("HAS_MEMBER", None, None) is None


# --------------------------------------------------------------- owns
def test_owns_person_to_organization_source() -> None:
    assert _cl("OWNS", "person", "organization") == RelationClass("owns", None, "source")


def test_owned_is_source() -> None:
    assert _cl("OWNED", "organization", "project") == RelationClass("owns", None, "source")


def test_owned_by_person_person_target() -> None:
    assert _cl("OWNED_BY", "person", "person") == RelationClass("owns", None, "target")


def test_is_owned_by_person_person_target() -> None:
    assert _cl("IS_OWNED_BY", "person", "person") == RelationClass("owns", None, "target")


def test_owned_by_unknown_kinds_is_none() -> None:
    assert _cl("OWNED_BY", None, None) is None


def test_owns_unknown_kinds_is_none() -> None:
    assert _cl("OWNS", None, None) is None


def test_owns_requires_person_or_organization_holder() -> None:
    assert _cl("OWNS", "organization", "person") == RelationClass("owns", None, "source")
    assert _cl("OWNS", "place", "organization") is None


@pytest.mark.parametrize("name,source,target", [
    ("OWNS", "place", "organization"),
    ("OWNS", "project", "person"),
    ("OWNED_BY", "place", "place"),
])
def test_owns_non_person_or_org_kinds_are_none(name: str, source: str | None, target: str | None) -> None:
    assert _cl(name, source, target) is None


# --------------------------------------------------------------- code edges are never social kinds
@pytest.mark.parametrize("name", [
    "MOVED_TO_PACKAGE",
    "OWNS_TOKEN_COUNT_POLICY",
    "MANAGES_TABLE",
    "HAS_METHOD",
    "OWNS_PACKAGE",
    "WALKS_UP_TO_PARENT_REPOSITORY",
])
def test_code_edges_are_none_between_unknown_kinds(name: str) -> None:
    assert _cl(name, None, None) is None


@pytest.mark.parametrize("name", [
    "MOVED_TO_PACKAGE",
    "OWNS_TOKEN_COUNT_POLICY",
    "MANAGES_TABLE",
    "HAS_METHOD",
    "OWNS_PACKAGE",
    "WALKS_UP_TO_PARENT_REPOSITORY",
])
def test_code_edges_are_none_between_non_person_kinds(name: str) -> None:
    assert _cl(name, "organization", "organization") is None
    assert _cl(name, "project", "file") is None


def test_unknown_name_is_none() -> None:
    assert _cl("FLURBLES_AT", "person", "person") is None


# --------------------------------------------------------------- normalization
@pytest.mark.parametrize("raw", [
    "father_of",
    "father-of",
    "Father Of",
    "  FATHER_OF  ",
    "is_father_of",
    "IS_FATHER_OF",
])
def test_normalization_variants_match_father_of(raw: str) -> None:
    assert _cl(raw, "person", "person") == RelationClass("family", "father", "source")


def test_repeated_separators_collapse() -> None:
    assert _cl("father__of", "person", "person") == RelationClass("family", "father", "source")
    assert _cl("father -- of", "person", "person") == RelationClass("family", "father", "source")


def test_whole_name_only_no_substring_match() -> None:
    # A name that merely contains a known relation is not matched.
    assert _cl("MY_FATHER_OF_RECORD", "person", "person") is None
    assert _cl("WORKS_AT_HOME", "person", "organization") is None


def test_empty_name_is_none() -> None:
    assert _cl("", "person", "person") is None
    assert _cl("   ", "person", "person") is None


def test_hyphenated_family_in_law_matches() -> None:
    assert _cl("MOTHER-IN-LAW", "person", "person") == RelationClass("family", "mother_in_law", "source")


# --------------------------------------------------------------- classify_role_word
@pytest.mark.parametrize("word,expected", [
    ("brother", RelationClass("family", "brother", "source")),
    ("sister", RelationClass("family", "sister", "source")),
    ("child", RelationClass("family", "child", "source")),
    ("parent", RelationClass("family", "parent", "source")),
    ("sibling", RelationClass("family", "sibling", "source")),
    ("mom", RelationClass("family", "mother", "source")),
    ("dad", RelationClass("family", "father", "source")),
    ("grandma", RelationClass("family", "grandmother", "source")),
    ("grandpa", RelationClass("family", "grandfather", "source")),
    ("wife", RelationClass("partner", "wife", "source")),
    ("husband", RelationClass("partner", "husband", "source")),
    ("spouse", RelationClass("partner", "spouse", "source")),
    ("partner", RelationClass("partner", "partner", "source")),
    ("girlfriend", RelationClass("partner", "girlfriend", "source")),
    ("boyfriend", RelationClass("partner", "boyfriend", "source")),
    ("fiance", RelationClass("partner", "fiance", "source")),
    ("fiancee", RelationClass("partner", "fiance", "source")),
    ("friend", RelationClass("friend", None, "source")),
    ("best_friend", RelationClass("friend", None, "source")),
    ("coworker", RelationClass("coworker", None, "source")),
    ("colleague", RelationClass("coworker", None, "source")),
    ("teammate", RelationClass("coworker", None, "source")),
    ("boss", RelationClass("manager_of", None, "source")),
    ("manager", RelationClass("manager_of", None, "source")),
])
def test_classify_role_word_maps_known_words(word: str, expected: RelationClass) -> None:
    assert classify_role_word(word) == expected


@pytest.mark.parametrize("word", ["", "   ", "nonsense", "doctor", "works_at", "friend_of"])
def test_classify_role_word_unknown_is_none(word: str) -> None:
    assert classify_role_word(word) is None


def test_classify_role_word_normalizes_case_and_separators() -> None:
    assert classify_role_word("Brother") == RelationClass("family", "brother", "source")
    assert classify_role_word("best friend") == RelationClass("friend", None, "source")
    assert classify_role_word("best-friend") == RelationClass("friend", None, "source")


def test_classify_role_word_never_returns_non_social_kinds() -> None:
    for word in ["works_at", "lives_in", "member_of", "owns", "moved_to_package"]:
        result = classify_role_word(word)
        assert result is None or result.kind in {"family", "partner", "friend", "coworker", "manager_of"}


# --------------------------------------------------------------- exports
def test_exported_in_all() -> None:
    assert "classify_relation" in rk.__all__
    assert "classify_role_word" in rk.__all__
    assert "RelationClass" in rk.__all__
    assert "Holder" in rk.__all__


def test_relation_class_is_frozen() -> None:
    result = RelationClass("family", "father", "source")
    with pytest.raises(Exception):
        result.kind = "partner"  # type: ignore[misc]
