"""Online check of the engine-neutral graph scan against Neo4j and FalkorDBLite."""

from __future__ import annotations

import json
import uuid as uuidlib

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from tests._falkor_indexes import build_installed_indexes
from tests._erasure_canary import (
    find_markers,
    graph_records,
    new_canary,
    vector_matches,
)

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def repo(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repository = FalkorLiteRepository(tmp_path / "scan.rdb", database="menhir_scan_test")
    try:
        build_installed_indexes(repository)
        yield repository
    finally:
        repository.close(force=True)


@pytest.mark.online
def test_graph_records_find_markers_vectors_ids_and_both_ends(repo) -> None:
    a_uuid = uuidlib.uuid4().hex
    b_uuid = uuidlib.uuid4().hex
    rel_uuid = uuidlib.uuid4().hex
    string_marker = new_canary("STR")
    list_marker = new_canary("LIST")
    json_marker = new_canary("JSON")
    expected_vector = [0.25, -0.5, 1.75, 3.5]
    vector_expression = "vecf32($emb)" if dialect_for(repo).native else "$emb"

    repo.execute(
        f"""
        CREATE (a:CanaryScan {{uuid: $a_uuid, text: $text, tags: $tags, json_text: $json}})
        CREATE (b:CanaryScan {{uuid: $b_uuid, name: 'target'}})
        CREATE (a)-[r:CANARY_REL {{
            uuid: $rel_uuid, text: $text, tags: $tags, json_text: $json
        }}]->(b)
        SET a.embedding = {vector_expression}, r.embedding = {vector_expression}
        RETURN a.uuid AS a, r.uuid AS r
        """,
        params={
            "a_uuid": a_uuid,
            "b_uuid": b_uuid,
            "rel_uuid": rel_uuid,
            "text": f"prefix-{string_marker}-suffix",
            "tags": ["plain", list_marker],
            "json": json.dumps({"payload": json_marker}),
            "emb": expected_vector,
        },
    )

    records = graph_records(repo)
    node = next(r for r in records if r.store == "node" and r.uuid == a_uuid)
    relationship = next(
        r for r in records if r.store == "relationship" and r.uuid == rel_uuid
    )

    assert node.labels == ("CanaryScan",)
    assert node.internal_id and node.internal_id != a_uuid
    assert relationship.labels == ("CANARY_REL",)
    assert relationship.internal_id and relationship.internal_id != rel_uuid
    assert relationship.start == a_uuid
    assert relationship.end == b_uuid
    assert vector_matches(node.properties["embedding"], expected_vector)
    assert vector_matches(relationship.properties["embedding"], expected_vector)
    assert not vector_matches(node.properties["embedding"], [9.0, 9.0, 9.0, 9.0])

    hits = find_markers(records, [string_marker, list_marker, json_marker])
    found = {(hit.store, hit.where, hit.key, hit.prop) for hit in hits}
    expected = {
        ("node", "CanaryScan", a_uuid, "text"),
        ("node", "CanaryScan", a_uuid, "tags"),
        ("node", "CanaryScan", a_uuid, "json_text"),
        ("relationship", "CANARY_REL", rel_uuid, "text"),
        ("relationship", "CANARY_REL", rel_uuid, "tags"),
        ("relationship", "CANARY_REL", rel_uuid, "json_text"),
    }
    assert expected <= found, found
