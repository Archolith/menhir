"""S2.1.5-F01 / S2.1.5-F02 / S2.1.4-F01: bind only on a successful lookup naming one owner."""

from __future__ import annotations

import pytest

from menhir.services.typed_scalar_rules import _resolve_subject

pytestmark = pytest.mark.unit


def _recording_relation_seam(rows):
    calls: list[tuple[str, str]] = []

    def seam(namespace, role):
        calls.append((namespace, role))
        return list(rows)
    seam.calls = calls
    return seam


def test_raising_namespace_lookup_abstains_without_relation_step() -> None:
    seam = _recording_relation_seam([{"uuid": "ent-bro", "name": "Brother Name"}])

    def namespace_lookup(ns, spellings):
        raise RuntimeError("repository down")

    assert _resolve_subject(
        "my brother", [], "ns", None,
        lookup_namespace_entities=namespace_lookup, lookup_relation_entities=seam,
    ) == (None, None)
    assert seam.calls == []                    # unknown namespace answer blocks the relation step


def test_empty_namespace_lookup_still_reaches_relation_step() -> None:
    seam = _recording_relation_seam([{"uuid": "ent-bro", "name": "Brother Name"}])
    uuid, display = _resolve_subject(
        "my brother", [], "ns", None,
        lookup_namespace_entities=lambda ns, spellings: [],
        lookup_relation_entities=seam,
    )
    assert (uuid, display) == ("ent-bro", "Brother Name")
    assert seam.calls == [("ns", "brother")]


@pytest.mark.parametrize(
    "rows",
    [
        [{"uuid": "ent-bro", "name": "Brother Name"}, {"uuid": "   ", "name": "Blank"}],
        [{"uuid": "   ", "name": "Blank"}, {"uuid": "ent-bro", "name": "Brother Name"}],
    ],
)
def test_blank_uuid_row_keeps_the_total_count_above_one(rows) -> None:
    seam = _recording_relation_seam(rows)
    assert _resolve_subject(
        "my brother", [], "ns", None, lookup_relation_entities=seam
    ) == (None, None)
    assert seam.calls == [("ns", "brother")]


def test_single_valid_relation_row_binds() -> None:
    seam = _recording_relation_seam([{"uuid": "ent-bro", "name": "Brother Name"}])
    assert _resolve_subject(
        "my brother", [], "ns", None, lookup_relation_entities=seam
    ) == ("ent-bro", "Brother Name")
