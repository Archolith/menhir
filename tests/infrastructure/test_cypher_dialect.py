"""Offline checks of the rendered text and the safety checks in ``cypher_dialect`` (#1220)."""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, dialect_for, literal_identifier
from menhir.infrastructure.falkor import FalkorLiteRepository


def test_dialect_for_picks_falkor_only_for_a_falkor_repository(tmp_path: Path) -> None:
    assert dialect_for(FalkorLiteRepository(tmp_path / "g.rdb")) is FALKOR
    assert dialect_for(object()) is NEO4J
    assert FALKOR.native and not NEO4J.native


def test_element_id() -> None:
    assert NEO4J.element_id("r") == "elementId(r)"
    assert FALKOR.element_id("r") == "toString(id(r))"


def test_now_binds_a_parameter_only_on_falkor() -> None:
    assert NEO4J.now("merge_now") == "datetime()"
    assert NEO4J.now_params("merge_now") == {}
    assert FALKOR.now("merge_now") == "$merge_now"
    params = FALKOR.now_params("merge_now")
    assert list(params) == ["merge_now"] and isinstance(params["merge_now"], str)


@pytest.mark.parametrize("bad", ["", "1x", "a-b", "x; MATCH (n) DELETE n", "$p"])
def test_parameter_names_are_validated(bad: str) -> None:
    with pytest.raises(ValueError):
        FALKOR.now(bad)
    with pytest.raises(ValueError):
        NEO4J.labels(bad, ["A"])


def test_is_string_not_null() -> None:
    assert NEO4J.is_string_not_null("f.uuid") == "(f.uuid IS :: STRING NOT NULL)"
    assert FALKOR.is_string_not_null("f.uuid") == "(f.uuid IS NOT NULL AND typeOf(f.uuid) = 'String')"


def test_labels() -> None:
    assert NEO4J.labels("ls", ["Entity", "Person"]) == (":$($ls)", {"ls": ["Entity", "Person"]})
    assert FALKOR.labels("ls", ["Entity", "Person"]) == (":`Entity`:`Person`", {})
    with pytest.raises(ValueError):
        FALKOR.labels("ls", [])


@pytest.mark.parametrize("bad", ["", "A B", "A`) DETACH DELETE (n", "A:B", "1A", None, 3])
def test_literal_identifier_refuses_anything_but_a_plain_identifier(bad: object) -> None:
    with pytest.raises(ValueError):
        literal_identifier(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        FALKOR.labels("ls", ["Entity", bad])  # type: ignore[list-item]


def test_literal_identifier_backticks_a_plain_identifier() -> None:
    assert literal_identifier("RELATES_TO") == "`RELATES_TO`"


def test_falkor_now_is_encode_instant_spelling() -> None:
    from datetime import UTC, datetime

    from menhir.infrastructure.cypher_dialect import _falkor_now
    from menhir.infrastructure.falkor import decode_instant, encode_instant

    value = _falkor_now()
    assert encode_instant(value) == value
    assert abs((decode_instant(value) - datetime.now(UTC)).total_seconds()) < 5
