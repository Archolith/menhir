"""Codec and round-trip tests for the fixed-graph loader (#727 A0)."""

from __future__ import annotations

import json

import pytest
from neo4j.time import Date, DateTime, Duration, Time

from tests.view_baselines.golden import GOLDEN_DIR
from tests.view_baselines.graph_fixture import (
    decode_value,
    dump_graph,
    encode_value,
    export_graph,
    load_graph,
    read_graph,
)


def test_codec_round_trips_temporal_and_vector_values():
    values = [
        DateTime(2026, 12, 2, 1, 2, 3, 123456789, tzinfo=None),
        Date(2026, 12, 2), Time(1, 2, 3, 4), Duration(days=2, seconds=3),
        [0.1, -2.5e-7, 1.0, 3], ["a", "b"], "x", 7, True,
    ]
    for value in values:
        encoded = json.loads(json.dumps(encode_value(value)))
        assert decode_value(encoded) == value
        assert type(decode_value(encoded)) is type(value)


def test_codec_rejects_unknown_types_and_non_finite_floats():
    with pytest.raises(TypeError):
        encode_value(object())
    with pytest.raises(ValueError):
        encode_value(float("nan"))


def test_dump_is_stable_and_parses_back():
    data = {"nodes": [{"id": "n00000", "labels": ["A"], "props": {"b": 1, "a": [0.5]}}],
            "relationships": []}
    text = dump_graph(data)
    assert text.endswith("\n") and "\r" not in text
    assert json.loads(text) == data
    assert dump_graph(json.loads(text)) == text


@pytest.mark.online
def test_load_then_export_round_trips_synthetic_graph(test_neo4j_repo):
    test_neo4j_repo.execute("MATCH (n) DETACH DELETE n")
    data = {
        "nodes": [
            {"id": "n00000", "labels": ["Entity", "Extra"],
             "props": {"uuid": "u-1", "v": [0.25, -1.5], "at": encode_value(DateTime(2026, 1, 2, 3, 4, 5))}},
            {"id": "n00001", "labels": ["Episodic"], "props": {"uuid": "u-2", "n": 3}},
        ],
        "relationships": [
            {"type": "MENTIONS", "start": "n00001", "end": "n00000", "props": {"w": 0.5}},
            {"type": "MENTIONS", "start": "n00001", "end": "n00000", "props": {"w": 0.75}},
        ],
    }
    data = json.loads(json.dumps(data))
    # stale state must not survive a load
    test_neo4j_repo.execute("CREATE (:Leftover {uuid: 'old'})")
    load_graph(test_neo4j_repo, data)
    assert export_graph(test_neo4j_repo) == data


@pytest.mark.online
def test_recall_fixture_round_trips(test_neo4j_repo):
    path = GOLDEN_DIR / "recall_graph.json"
    if not path.exists():
        pytest.fail("missing recall_graph.json; generate with MENHIR_UPDATE_VIEW_BASELINES=1")
    data = read_graph(path)
    test_neo4j_repo.execute("CREATE (:Leftover {uuid: 'old'})")
    load_graph(test_neo4j_repo, data)
    assert export_graph(test_neo4j_repo) == data
    assert dump_graph(data) == path.read_bytes().decode("utf-8"), "fixture file is not in canonical form"
