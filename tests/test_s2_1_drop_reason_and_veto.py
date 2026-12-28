"""Unit 6: duration drop reason (S2.1.1-F05) and curly-apostrophe veto (S2.1.2-F02)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from menhir.services.typed_scalar_rules import parse_scalar_row
from menhir.services.typed_scalar_rules_semantics import _occurrence_vetoed_v2

_CURLY = "\u2019"


@dataclass(frozen=True)
class _Ep:
    uuid: str
    content: str


def _duration_row(*, value, unit, stated_span):
    return {
        "episode": 0,
        "subject": "user",
        "attribute": "workout_duration",
        "scope": "",
        "value_kind": "duration",
        "unit": unit,
        "operation": "absolute",
        "value": value,
        "when": "",
        "stated_span": stated_span,
    }


def _parse(row, content):
    drops: list[str] = []
    proposal = parse_scalar_row(row, [_Ep("ep-1", content)], drops.append)
    return proposal, drops


@pytest.mark.unit
def test_duration_known_unit_with_bad_value_drops_value_failed_validation():
    row = _duration_row(value="soon", unit="minutes", stated_span="workout lasts soon")
    proposal, drops = _parse(row, "My workout lasts soon.")
    assert proposal is None
    assert drops == ["value_failed_validation"]


@pytest.mark.unit
def test_duration_unknown_unit_still_drops_duration_unit_unresolved():
    row = _duration_row(value=2, unit="fortnights", stated_span="workout lasts 2 fortnights")
    proposal, drops = _parse(row, "My workout lasts 2 fortnights.")
    assert proposal is None
    assert drops == ["duration_unit_unresolved"]


@pytest.mark.unit
def test_duration_known_unit_with_valid_value_is_kept():
    row = _duration_row(value=2, unit="minutes", stated_span="workout lasts 2 minutes")
    proposal, drops = _parse(row, "My workout lasts 2 minutes.")
    assert drops == []
    assert proposal is not None
    assert proposal.value == 120
    assert proposal.unit == "seconds"


# The span sits on the happening verb; only the apostrophe of the prefix varies.
@pytest.mark.unit
@pytest.mark.parametrize(
    "prefix,expected",
    [
        ("If I've", True),
        ("I've", False),
        ("I haven't", True),
    ],
)
def test_curly_apostrophe_prefix_vetoes_like_the_straight_spelling(prefix, expected):
    span = "visited the museum"
    answers = []
    for apostrophe in ("'", _CURLY):
        content = f"{prefix.replace(chr(39), apostrophe)} {span}."
        start = content.index(span)
        answers.append(_occurrence_vetoed_v2(content, start, start + len(span)))
    assert answers == [expected, expected]
