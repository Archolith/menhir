"""S2.1.2-F01: a month needs a month's first letters and ending, not just its first letters."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.services.typed_scalar_rules import parse_scalar_row
from menhir.services.typed_scalar_rules_temporal import parse_source_date

EPISODE_REF = "2026-07-20T15:00:00-05:00"


@pytest.mark.parametrize("span", [
    "novel 3, 2024",
    "married 12 years",
    "marathon 3 times",
    "decade 10",
    "octopus 8",
])
def test_non_month_words_are_not_dates(span: str) -> None:
    assert parse_source_date(span, EPISODE_REF) == (None, False)


@pytest.mark.parametrize("name,month", [
    ("January", 1), ("February", 2), ("March", 3), ("April", 4),
    ("May", 5), ("June", 6), ("July", 7), ("August", 8),
    ("September", 9), ("October", 10), ("November", 11), ("December", 12),
    ("Jan", 1), ("Feb", 2), ("Mar", 3), ("Apr", 4), ("Jun", 6), ("Jul", 7),
    ("Aug", 8), ("Sep", 9), ("Sept", 9), ("Sept.", 9), ("Oct", 10), ("Nov", 11), ("Dec", 12),
])
def test_month_names_resolve(name: str, month: int) -> None:
    expected = f"2024-{month:02d}-03T00:00:00-05:00"
    assert parse_source_date(f"{name} 3, 2024", EPISODE_REF) == (expected, False)


@pytest.mark.parametrize("name,month", [
    ("Janurary", 1), ("Januray", 1), ("Febuary", 2), ("Feburary", 2), ("Marhc", 3), ("Aprill", 4),
    ("Jully", 7), ("Augst", 8), ("Septemeber", 9), ("Septembre", 9),
    ("Octuber", 10), ("Novemeber", 11), ("Decemeber", 12),
])
def test_misspelled_month_names_resolve(name: str, month: int) -> None:
    expected = f"2024-{month:02d}-03T00:00:00-05:00"
    assert parse_source_date(f"{name} 3, 2024", EPISODE_REF) == (expected, False)


@pytest.mark.parametrize("name", ["March", "Febuary"])
def test_month_day_without_year_is_still_specific(name: str) -> None:
    assert parse_source_date(f"{name} 3", EPISODE_REF) == (None, True)


def test_money_row_with_a_misspelled_month_keeps_the_stated_date() -> None:
    span = "my rent was set to $500 on Febuary 3, 2024"
    episode = SimpleNamespace(uuid="ep-1", content=span, reference_time=EPISODE_REF)
    row = {
        "episode": 0, "subject": "user", "attribute": "rent", "scope": "",
        "value_kind": "money", "unit": "usd", "operation": "absolute",
        "value": 500, "stated_span": span,
    }
    drops: list[str] = []
    proposal = parse_scalar_row(row, [episode], drops.append)
    assert drops == []
    assert proposal is not None
    assert proposal.when == "2024-02-03T00:00:00-05:00"


@pytest.mark.parametrize("span,attribute,expected", [
    ("I have been married 12 years", "years_married", 12),
    ("I've run the marathon 3 times", "marathon_finishes", 3),
])
def test_parse_scalar_row_keeps_the_count(span: str, attribute: str, expected: int) -> None:
    episode = SimpleNamespace(uuid="ep-1", content=span, reference_time=EPISODE_REF)
    row = {
        "episode": 0, "subject": "user", "attribute": attribute, "scope": "",
        "value_kind": "count", "unit": "", "operation": "absolute",
        "value": expected, "stated_span": span,
    }
    drops: list[str] = []
    proposal = parse_scalar_row(row, [episode], drops.append)
    assert drops == []
    assert proposal is not None
    assert proposal.value == expected
