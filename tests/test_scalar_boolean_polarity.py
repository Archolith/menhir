"""Negated-possession boolean spans never classify as True (issue #1505).

`have not` / `have no` / `has never` must read False (or abstain), never True. Before the fix the
positive `<pronoun> have|has` pattern matched these spans with no negation guard, so the correct
False row was dropped as `boolean_source_mismatch`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from menhir.services.typed_scalar_rules import parse_scalar_row

pytestmark = [pytest.mark.unit]

REF = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _parse(sentence: str, span: str, attribute: str, value: bool):
    ep = SimpleNamespace(uuid="ep-1", content=sentence, reference_time=REF)
    row = {"subject": "I", "attribute": attribute, "operation": "absolute", "stated_span": span,
           "value_kind": "boolean", "value": value, "unit": "", "scope": "", "display": "", "episode": 0}
    drops: list[str] = []
    return parse_scalar_row(row, [ep], drops.append), drops


def test_negated_possession_boolean_is_false_never_true() -> None:
    cases = [
        ("I have not finished the course.", "I have not finished the course", "finished_course"),
        ("I have no passport.", "I have no passport", "has_passport"),
        ("She has never smoked.", "she has never smoked", "smokes"),
    ]
    for sentence, span, attribute in cases:
        # A True model value contradicts the negated span: it must be dropped, never admitted.
        proposal, drops = _parse(sentence, span, attribute, True)
        assert proposal is None, (span, drops)
        assert drops == ["boolean_source_mismatch"], (span, drops)

        # The correct False value must be admitted rather than silently lost.
        proposal, drops = _parse(sentence, span, attribute, False)
        assert proposal is not None, (span, drops)
        assert proposal.value is False, span
