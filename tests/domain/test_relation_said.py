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
