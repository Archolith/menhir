"""S2.1.1-F02/S2.1.1-F03: quotes keep their own ": +5", and an inner episode must be a real int."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from menhir.services.typed_scalar_perception import extract_typed_scalars_once

_ABSENT = object()


@dataclass(frozen=True)
class _Ep:
    uuid: str
    content: str


def _raw_llm(text: str) -> Callable[[str, str], str]:
    """A fake LlmComplete returning `text` verbatim, so the raw JSON can carry hand-written edges."""

    def complete(system: str, user: str) -> str:
        return text

    return complete


def _llm(rows: object) -> Callable[[str, str], str]:
    return _raw_llm(json.dumps(rows))


def _row(span: str, **over: object) -> dict:
    row: dict = dict(
        subject="user", attribute="coins", scope="", value_kind="count",
        unit="", operation="absolute", value=5, when="", stated_span=span,
    )
    row.update(over)
    return row


# One response holding both forms: a bare "+5" for the value and the same text inside a quote.
_PLUS_PAYLOAD = (
    '[{"episode": 0, "subject": "user", "attribute": "coins", "scope": "",'
    ' "value_kind": "count", "unit": "", "operation": "delta", "value": +5, "when": "",'
    ' "stated_span": "balance change: +5 coins"}]'
)


@pytest.mark.unit
def test_a_plus_number_is_rescued_outside_a_string_and_kept_inside_one():
    episodes = [_Ep(uuid="ep-0", content="My balance change: +5 coins today.")]
    drops: list[str] = []
    out = extract_typed_scalars_once(episodes, _raw_llm(_PLUS_PAYLOAD), on_drop=drops.append)
    assert drops == []
    assert [(p.value, p.stated_span) for p in out] == [(5, "balance change: +5 coins")]


@pytest.mark.unit
def test_a_string_with_an_escaped_quote_before_a_plus_number_is_unchanged():
    quote = 'He said "spent: +5 coins"'
    episodes = [_Ep(uuid="ep-0", content=f"{quote} then left.")]
    payload = (
        '[{"episode": 0, "subject": "user", "attribute": "coins", "scope": "",'
        ' "value_kind": "count", "unit": "", "operation": "absolute", "value": +5, "when": "",'
        ' "stated_span": "He said \\"spent: +5 coins\\""}]'
    )
    drops: list[str] = []
    out = extract_typed_scalars_once(episodes, _raw_llm(payload), on_drop=drops.append)
    assert drops == []
    assert [p.stated_span for p in out] == [quote]
    assert out[0].value == 5


@pytest.mark.unit
def test_a_delta_row_quoting_a_plus_number_is_kept_end_to_end():
    episodes = [_Ep(uuid="ep-0", content="My coin balance change: +5 coins this week.")]
    rows = [{
        "episode": 0, "observations": [
            _row("balance change: +5 coins", operation="delta", value=5),
        ],
    }]
    drops: list[str] = []
    out = extract_typed_scalars_once(episodes, _llm(rows), on_drop=drops.append)
    assert drops == []
    assert [(p.attribute, p.operation, p.value) for p in out] == [("coins", "delta", 5)]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("envelope_index", "supplied"),
    [(0, False), (0, 0.0), (0, "0"), (1, True)],
    ids=["false", "decimal", "string", "true"],
)
def test_a_non_int_inner_episode_is_a_mismatch(envelope_index, supplied):
    episodes = [
        _Ep(uuid="ep-0", content="I have 5 coins."),
        _Ep(uuid="ep-1", content="I have 8 books."),
    ]
    observed = ("5 coins", "8 books")[envelope_index]
    inner = _row(observed, episode=supplied)
    rows = [
        {"episode": index, "observations": [inner] if index == envelope_index else []}
        for index in range(2)
    ]
    drops: list[str] = []
    assert extract_typed_scalars_once(episodes, _llm(rows), on_drop=drops.append) == []
    assert drops == ["episode_envelope_mismatch"]


@pytest.mark.unit
@pytest.mark.parametrize("supplied", [0, None, _ABSENT], ids=["zero", "null", "absent"])
def test_a_matching_null_or_absent_inner_episode_is_kept(supplied):
    episodes = [_Ep(uuid="ep-0", content="I have 5 coins.")]
    inner = _row("5 coins") if supplied is _ABSENT else _row("5 coins", episode=supplied)
    drops: list[str] = []
    out = extract_typed_scalars_once(
        episodes, _llm([{"episode": 0, "observations": [inner]}]), on_drop=drops.append)
    assert drops == []
    assert [(p.attribute, p.value) for p in out] == [("coins", 5)]
