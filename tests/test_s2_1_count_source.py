"""S2.1.1-F01/S2.1.1-F04: count words read zero, and a count range must be the whole count."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.services.typed_scalar_rules import (
    _count_value_from_source,
    parse_scalar_row,
)

EPISODE_REF = "2026-07-20T15:00:00-05:00"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("span", "model_value", "expected"),
    [
        ("I have zero cats", 0, 0),
        ("I have twenty-five cats", 25, 25),
        ("it ranges from 2 to 3", [2, 3], [2, 3]),
        ("from 30 to 40 coins", [30, 40], [30, 40]),
        ("between zero and 5 cats", [0, 5], [0, 5]),
    ],
)
def test_count_reads_zero_and_an_unambiguous_range(
    span: str, model_value: int | list[int], expected: int | list[int],
) -> None:
    assert _count_value_from_source(span, "absolute", model_value) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "span",
    [
        "I have 5 cats and between 2 and 3 dogs",
        "between 2 and 3 dogs and 5 cats",
        "my cats went from 2 to 3",
        "my cats went from zero to 5",
        "I increased my team from 2 to 3",
    ],
)
def test_count_range_gives_no_value_when_the_source_is_not_a_bare_range(span: str) -> None:
    assert _count_value_from_source(span, "absolute", None) is None


@pytest.mark.unit
def test_parse_scalar_row_keeps_a_zero_count() -> None:
    span = "I have zero cats"
    episode = SimpleNamespace(uuid="ep-1", content=span, reference_time=EPISODE_REF)
    row = {
        "episode": 0, "subject": "user", "attribute": "cats", "scope": "",
        "value_kind": "count", "unit": "", "operation": "absolute",
        "value": 0, "stated_span": span,
    }
    drops: list[str] = []
    proposal = parse_scalar_row(row, [episode], drops.append)
    assert drops == []
    assert proposal is not None
    assert proposal.value == 0
