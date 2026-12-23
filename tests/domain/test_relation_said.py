"""``find_relations``: every canonical role said as ``<owner> <role>`` in a text (offline, pure)."""

from __future__ import annotations

import pytest

from menhir.domain import relation_said as rs
from menhir.domain.relation_said import find_relations

pytestmark = pytest.mark.unit


# --------------------------------------------------------------- acceptance cases
def test_owner_role_in_a_sentence() -> None:
    assert find_relations("Sam is the user's brother") == frozenset({"brother"})


def test_two_relations_in_one_text() -> None:
    assert find_relations("my mom and my boss") == frozenset({"mother", "boss"})


def test_third_party_owner_is_ignored() -> None:
    assert find_relations("his brother") == frozenset()


def test_role_glued_to_owner_is_not_a_match() -> None:
    assert find_relations("mybrother") == frozenset()


def test_two_word_role_matches() -> None:
    assert find_relations("my best friend") == frozenset({rs._ROLE_LOOKUP["best friend"]})


# --------------------------------------------------------------- vocabulary coverage
@pytest.mark.parametrize("role", rs._ROLES)
def test_every_vocabulary_role_is_found_under_each_owner(role: str) -> None:
    expected = rs._SYNONYMS.get(role, role)
    for owner in rs._OWNERS:
        assert find_relations(f"{owner} {role}") == frozenset({expected})


@pytest.mark.parametrize("raw,canonical", [
    ("my mom", "mother"),
    ("my dad", "father"),
    ("my grandma", "grandmother"),
    ("my grandpa", "grandfather"),
    ("my co-worker", "coworker"),
    ("my neighbour", "neighbor"),
    ("my fiancee", "fiance"),
])
def test_synonyms_map_to_one_canonical_role(raw: str, canonical: str) -> None:
    assert find_relations(raw) == frozenset({canonical})


def test_hyphen_and_space_spellings_agree() -> None:
    assert find_relations("my brother-in-law") == frozenset({"brother-in-law"})
    assert find_relations("my brother in law") == frozenset({"brother-in-law"})


# --------------------------------------------------------------- normalization
@pytest.mark.parametrize("raw,expected", [
    ("  MY BROTHER  ", "brother"),
    ("My   Brother", "brother"),
    ("the user's sister", "sister"),
    ("user's sister", "sister"),
    ("Our Father", "father"),
])
def test_whitespace_case_and_owner_variants_normalized(raw: str, expected: str) -> None:
    assert find_relations(raw) == frozenset({expected})


# --------------------------------------------------------------- near-misses find nothing
@pytest.mark.parametrize("text", [
    "",
    "   ",
    "brother",                 # no owner
    "the brother",             # wrong owner
    "her sister",              # third-party owner
    "Sam",                     # a bare name
    "my brotherly",            # not a role
    "the user brother",        # missing possessive on "user"
    "my 2nd brother",          # description, not the fixed vocabulary
])
def test_near_misses_find_nothing(text: str) -> None:
    assert find_relations(text) == frozenset()


def test_truncated_hyphenated_role_falls_back_to_the_short_role() -> None:
    # "-" is a word separator, so "my brother-in" is "my brother" followed by a stray word.
    assert find_relations("my brother-in") == frozenset({"brother"})


def test_extra_words_around_the_relation_still_match() -> None:
    # Unlike parse_relation_said, find_relations scans the whole text.
    assert find_relations("my brother Sam") == frozenset({"brother"})
    assert find_relations("my brother and my sister") == frozenset({"brother", "sister"})


def test_result_is_a_frozenset() -> None:
    assert isinstance(find_relations("my mom"), frozenset)


def test_exported_in_all() -> None:
    assert "find_relations" in rs.__all__


# --------------------------------------------------------------- relations_in_noun_phrase
def test_noun_phrase_exported_in_all() -> None:
    assert "relations_in_noun_phrase" in rs.__all__


@pytest.mark.parametrize("text,expected", [
    ("my brother", "brother"),
    ("our mother", "mother"),
    ("the user's sister", "sister"),
    ("user's father", "father"),
    ("My   Brother", "brother"),
    ("my best friend", "best friend"),
])
def test_noun_phrase_whole_text(text: str, expected: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset({rs._SYNONYMS.get(expected, expected)})


@pytest.mark.parametrize("text", [
    "my brother sam",
    "my brother sam smith",
    "our sister anna",
])
def test_noun_phrase_prefix_before_a_name(text: str) -> None:
    role = text.split()[1]
    assert rs.relations_in_noun_phrase(text) == frozenset({role})


@pytest.mark.parametrize("text,expected", [
    ("sam, my brother", "brother"),
    ("sam - my brother", "brother"),
    ("sam (my brother)", "brother"),
    ("sam (my brother), who is tall", "brother"),
])
def test_noun_phrase_appositive(text: str, expected: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset({expected})


@pytest.mark.parametrize("text,expected", [
    ("sam is my brother", "brother"),
    ("sam was my brother", "brother"),
    ("sam is the user's brother", "brother"),
    ("sam is my brother.", "brother"),
    ("sam is my brother, and that is that", "brother"),
])
def test_noun_phrase_copula(text: str, expected: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset({expected})


def test_noun_phrase_synonym_maps_to_canonical() -> None:
    assert rs.relations_in_noun_phrase("my mom") == frozenset({"mother"})


@pytest.mark.parametrize("text", [
    "",
    "   ",
    "his brother",
    "sam's wife",
    "mybrother",
    "my",
    "my pilot",
    "the brother",
    "her sister",
    "my brotherly",
])
def test_noun_phrase_near_misses_find_nothing(text: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset()


def test_noun_phrase_two_roles_in_one_text_is_empty() -> None:
    assert rs.relations_in_noun_phrase("sam is my brother and my boss") == frozenset()


def test_noun_phrase_result_is_a_frozenset() -> None:
    assert isinstance(rs.relations_in_noun_phrase("my mom"), frozenset)


# --------------------------------------------------------------- possessive guard (item 1)
@pytest.mark.parametrize("text", [
    "my brother's friend Tom",
    "Ana is the user's brother's wife.",
    "my brother\u2019s friend Tom",
    "my brother\u2019s friend",
    "my brothers' friend",
    "sam, my brother's friend",
    "sam (my brother's friend)",
    "sam is my brother's friend",
])
def test_noun_phrase_possessive_role_is_not_accepted(text: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset()


def test_noun_phrase_prefix_form_keeps_the_possessive_guard() -> None:
    assert rs.relations_in_noun_phrase("my brother sam") == frozenset({"brother"})
    assert rs.relations_in_noun_phrase("my brother's sam") == frozenset()


# --------------------------------------------------------------- dash appositive (item 2)
@pytest.mark.parametrize("text", [
    "Sam met the user's brother at work.",
    "Sam met the user's brother at work",
    "Sam saw my brother yesterday",
    "Sam and my brother went home",
])
def test_noun_phrase_prose_with_a_relation_is_not_an_appositive(text: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset()


@pytest.mark.parametrize("text,expected", [
    ("Sam - my brother", "brother"),
    ("Sam \u2013 my brother", "brother"),
    ("Sam \u2014 my brother", "brother"),
    ("Sam (my brother)", "brother"),
    ("Sam, my brother", "brother"),
])
def test_noun_phrase_appositive_separators(text: str, expected: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset({expected})


def test_dash_appositive_helper_is_gone() -> None:
    assert not hasattr(rs, "_dash_appositive_role")

@pytest.mark.parametrize("text", [
    "sam, my brother at acme",
    "sam (my brother at acme)",
    "sam is my brother at acme",
    "sam is my brother and my boss",
    "my brother at acme",
    "my brother and my boss",
])
def test_noun_phrase_role_must_end_the_phrase(text: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset()

@pytest.mark.parametrize("text,expected", [
    ("my brother", "brother"),
    ("my brother.", "brother"),
    ("my brother,", "brother"),
    ("my brother;", "brother"),
    ("my brother and then some", "brother"),
    ("sam, my brother.", "brother"),
    ("sam (my brother)", "brother"),
    ("sam is my brother.", "brother"),
    ("sam is my brother, and that is that", "brother"),
])
def test_noun_phrase_role_ending_the_phrase_is_accepted(text: str, expected: str) -> None:
    assert rs.relations_in_noun_phrase(text) == frozenset({expected})


# --------------------------------------------------------------- copula_role_for
def test_copula_role_for_exported_in_all() -> None:
    assert "copula_role_for" in rs.__all__


@pytest.mark.parametrize("subject,text,expected", [
    ("Sam", "Sam is the user's brother. He works at Acme.", "brother"),
    ("Sam", "Sam was my brother.", "brother"),
    ("sam", "SAM IS MY BROTHER.", "brother"),
    ("Sam", "Sam is my brother", "brother"),
    ("Sam", "Sam is my brother, and that is that", "brother"),
    ("Sam", "Sam is my mom.", "mother"),
])
def test_copula_role_for_subject_sentence(subject: str, text: str, expected: str) -> None:
    assert rs.copula_role_for(subject, text) == expected


@pytest.mark.parametrize("subject,text", [
    ("Tom", "Tom is a friend. The user's brother is Sam."),
    ("Sam", "Sam met the user's brother at work."),
    ("Sam", "Sam is my brother's friend."),
    ("Sam", "Sam is my brother at acme."),
    ("Sam", "Sam is my brother and my boss."),
    ("Sam", "Sam is a friend."),
    ("Sam", "Sam is my pilot."),
    ("Sam", ""),
    ("", "Sam is my brother."),
])
def test_copula_role_for_near_misses(subject: str, text: str) -> None:
    assert rs.copula_role_for(subject, text) is None

def test_copula_role_for_requires_the_subject_at_a_sentence_start() -> None:
    assert rs.copula_role_for("Sam", "I met Sam is my brother.") is None
    assert rs.copula_role_for("Sam", "Sam is my brother. Sam is my boss.") == "brother"


def test_a_possessive_role_names_someone_else() -> None:
    from menhir.domain.relation_said import find_relations

    assert find_relations("Lena is the user's brother's wife") == frozenset()
    assert find_relations("the user's brother is Sam") == frozenset({"brother"})


def test_a_curly_apostrophe_reads_like_a_straight_one() -> None:
    from menhir.domain.relation_said import find_relations, parse_relation_said

    assert parse_relation_said("the user\u2019s brother") == "brother"
    assert find_relations("Sam is the user\u2019s brother") == frozenset({"brother"})
