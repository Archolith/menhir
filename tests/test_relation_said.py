"""E2d part 3: ``parse_relation_said`` table (offline, pure)."""

from __future__ import annotations

import pytest

from menhir.domain import relation_said as rs
from menhir.domain.relation_said import parse_relation_said

pytestmark = pytest.mark.unit


# --------------------------------------------------------------- every vocabulary entry matches
@pytest.mark.parametrize("role", rs._ROLES)
def test_every_vocabulary_role_matches_under_each_owner(role: str) -> None:
    expected = rs._SYNONYMS.get(role, role)
    for owner in rs._OWNERS:
        assert parse_relation_said(f"{owner} {role}") == expected


# --------------------------------------------------------------- synonyms map to one canonical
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
    assert parse_relation_said(raw) == canonical


def test_hyphen_and_space_spellings_agree() -> None:
    # "-" is treated as a word separator, so the hyphenated and spaced spellings are the same role.
    assert parse_relation_said("my brother-in-law") == "brother-in-law"
    assert parse_relation_said("my brother in law") == "brother-in-law"


def test_two_word_role_matches() -> None:
    assert parse_relation_said("my best friend") == "best friend"


# --------------------------------------------------------------- normalization
@pytest.mark.parametrize("raw,expected", [
    ("  MY BROTHER  ", "brother"),
    ("My   Brother", "brother"),
    ("my brother's", "brother"),
    ("the user's sister", "sister"),
    ("user's sister", "sister"),
    ("Our Father", "father"),
])
def test_whitespace_case_and_trailing_possessive_normalized(raw: str, expected: str) -> None:
    assert parse_relation_said(raw) == expected


# --------------------------------------------------------------- near-misses must return None
@pytest.mark.parametrize("text", [
    "",
    "   ",
    "brother",                 # no owner
    "the brother",             # wrong owner
    "his brother",             # third-party owner
    "her sister",
    "Sam",                     # a bare name
    "my",                      # owner with no role
    "my car",                  # unknown role
    "my brother Sam",          # extra words
    "my brother and sister",   # extra words
    "my brother-in-law's dog", # extra words
    "brother of mine",         # wrong shape
    "my best",                 # partial two-word role
    "my brotherly",            # not a role
    "my brother-in",           # truncated role
    "the user brother",        # missing possessive on "user"
    "my 2nd brother",          # description, not the fixed vocabulary
])
def test_near_misses_return_none(text: str) -> None:
    assert parse_relation_said(text) is None


def test_my_brother_is_not_a_self_token() -> None:
    # "my brother" must never be treated as a first-person self subject.
    from menhir.services.typed_scalar_rules_binding import _is_self_reference

    assert _is_self_reference("my brother") is False
    assert parse_relation_said("my brother") == "brother"
