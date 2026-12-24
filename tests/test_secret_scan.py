from __future__ import annotations

import json
import re
from types import SimpleNamespace

from typer.testing import CliRunner

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.services import secret_scan
from menhir.services.secret_scan import scan_namespace as _scan_namespace

AWS = "AKIAIOSFODNN7EXAMPLE"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def scan_namespace(execute, namespace):
    return _scan_namespace(build_graph_backend(SimpleNamespace(execute=execute)), namespace)


def _rows() -> list[dict]:
    return [
        {"uuid": "a1", "labels": ["Entity"], "type": "SEMANTIC", "content": f"key {AWS}",
         "summary": None, "name": "n", "text": None, "diff": None},
        {"uuid": "a2", "labels": ["Episodic"], "type": "EPISODIC", "content": f"{AWS} and {GH}",
         "summary": None, "name": "e", "text": None, "diff": None},
        {"uuid": "a3", "labels": ["Entity"], "type": "SEMANTIC", "content": "plain prose",
         "summary": None, "name": "p", "text": None, "diff": None},
    ]


def _fake_execute(rows):
    calls = []

    def execute(query, params):
        calls.append((query, dict(params)))
        if "RELATES_TO" in query or "n:Evidence" in query:
            return []
        return [r for r in rows if r["uuid"] > params["after"]][: params["batch"]]

    execute.calls = calls  # type: ignore[attr-defined]
    return execute


def test_counts_by_type_and_kind_without_values() -> None:
    report = scan_namespace(_fake_execute(_rows()), "work")
    data = report.to_dict()
    assert data["nodes_scanned"] == 3 and data["nodes_with_hits"] == 2
    assert {"memory_type": "SEMANTIC", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert AWS not in json.dumps(data) and GH not in json.dumps(data)


def test_query_is_read_only() -> None:
    execute = _fake_execute(_rows())
    scan_namespace(execute, "work")
    for query, _ in execute.calls:
        assert not re.search(r"\b(CREATE|MERGE|SET|DELETE|REMOVE)\b", query.upper())


def test_pages_through_all_batches(monkeypatch) -> None:
    monkeypatch.setattr(secret_scan, "BATCH", 2)
    execute = _fake_execute(_rows())
    report = scan_namespace(execute, "work")
    node_pages = [c for c in execute.calls if "MATCH (n)\n" in c[0]]
    assert report.nodes_scanned == 3 and len(node_pages) == 2


def test_cli_prints_counts_only_and_exits_1_on_findings(monkeypatch) -> None:
    from menhir.cli import app

    class FakeNeo4j:
        def __init__(self, **_kw):
            self.execute = _fake_execute(_rows())

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

    monkeypatch.setattr("menhir.infrastructure.neo4j.Neo4jRepository", FakeNeo4j)
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda *a, **k: None)
    result = CliRunner().invoke(app, ["secrets", "scan", "--namespace", "work"])
    assert result.exit_code == 1
    assert "with_hits=2" in result.output
    assert AWS not in result.output and GH not in result.output
    as_json = CliRunner().invoke(app, ["secrets", "scan", "--namespace", "work", "--json"])
    assert json.loads(as_json.output)["nodes_with_hits"] == 2


def test_scan_scopes_through_the_shared_tenancy_predicate() -> None:
    from menhir.domain.namespace import tenant_scope_cypher

    execute = _fake_execute(_rows())
    scan_namespace(execute, "work")
    query, params = execute.calls[0]
    assert tenant_scope_cypher("n") in query
    assert params["tenant_namespaces"] and "work" in params["tenant_namespaces"]


def _fake_composite_execute(
    *,
    node_rows: list[dict] | None = None,
    evidence_rows: list[dict] | None = None,
    edge_rows: list[dict] | None = None,
):
    """Simulate the three Cypher queries with exact composite-cursor filtering and ordering."""
    calls = []

    def _filter_source(rows: list[dict], params: dict) -> list[dict]:
        after = params["after"]
        after_elem = params["after_element_id"]
        tie_all = params["tie_all"]
        tie_after_elem = params["tie_after_elem"]
        matched = []
        for row in rows:
            key = str(row["uuid"])
            elem = str(row["scan_element_id"])
            if key > after or (
                key == after and (tie_all or (tie_after_elem and elem > after_elem))
            ):
                matched.append(row)
        matched.sort(key=lambda r: (str(r["uuid"]), str(r["scan_element_id"])))
        return matched[: params["batch"]]

    def execute(query, params):
        calls.append((query, dict(params)))
        if "n:Evidence" in query:
            return _filter_source(evidence_rows or [], params)
        if "RELATES_TO" in query:
            return _filter_source(edge_rows or [], params)
        return _filter_source(node_rows or [], params)

    execute.calls = calls  # type: ignore[attr-defined]
    return execute


def test_tied_keys_within_query_straddling_page_boundary(monkeypatch) -> None:
    monkeypatch.setattr(secret_scan, "BATCH", 2)
    nodes = [
        {"uuid": "dup", "scan_element_id": "4:db:1", "labels": ["Entity"], "type": "SEMANTIC",
         "content": f"first {AWS}"},
        {"uuid": "dup", "scan_element_id": "4:db:2", "labels": ["Entity"], "type": "SEMANTIC",
         "content": "clean middle"},
        {"uuid": "dup", "scan_element_id": "4:db:3", "labels": ["WorkArtifact"], "type": None,
         "body": f"third {GH}"},
        {"uuid": "z99", "scan_element_id": "4:db:4", "labels": ["Entity"], "type": "SEMANTIC",
         "content": "clean tail"},
    ]
    report = scan_namespace(_fake_composite_execute(node_rows=nodes), "work")
    data = report.to_dict()
    assert data["nodes_scanned"] == 4
    assert data["nodes_with_hits"] == 2
    assert {"memory_type": "SEMANTIC", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert {"memory_type": "WorkArtifact", "kind": "GitHub Token", "nodes": 1} in data["matches"]


def test_tied_keys_across_query_sources_straddling_page_boundary(monkeypatch) -> None:
    nodes = [
        {"uuid": "same", "scan_element_id": "1", "labels": ["Entity"], "type": "SEMANTIC",
         "content": f"node {AWS}"},
    ]
    evidence = [
        {"uuid": "same", "scan_element_id": "1", "labels": ["Evidence"], "type": None,
         "note": f"evidence {GH}"},
    ]
    edges = [
        {"uuid": "same", "scan_element_id": "1", "labels": ["RELATES_TO"], "type": None,
         "fact": f"edge {AWS}"},
    ]
    for batch_size in (1, 2):
        monkeypatch.setattr(secret_scan, "BATCH", batch_size)
        report = scan_namespace(
            _fake_composite_execute(node_rows=nodes, evidence_rows=evidence, edge_rows=edges),
            "work",
        )
        data = report.to_dict()
        assert data["nodes_scanned"] == 3
        assert data["nodes_with_hits"] == 3
        assert {"memory_type": "SEMANTIC", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
        assert {"memory_type": "Evidence", "kind": "GitHub Token", "nodes": 1} in data["matches"]
        assert {"memory_type": "RELATES_TO", "kind": "AWS Access Key", "nodes": 1} in data["matches"]


def test_cursor_codec_and_dialect_element_id() -> None:
    import pytest

    from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
    from menhir.infrastructure.secret_scan_queries import (
        decode_scan_cursor,
        encode_scan_cursor,
        secret_scan_page,
    )

    encoded = encode_scan_cursor('k:with"special', "1:evidence", "4:db:99")
    assert decode_scan_cursor(encoded) == ('k:with"special', "1:evidence", "4:db:99")
    assert decode_scan_cursor("") == ("", "", "")
    assert decode_scan_cursor("legacy-uuid") == ("legacy-uuid", "", "")
    with pytest.raises(ValueError, match="malformed secret scan cursor"):
        decode_scan_cursor("scan-cursor:v1:[1,2]")

    neo4j_exec = _fake_composite_execute()
    secret_scan_page(neo4j_exec, "work", after="", limit=5, dialect=NEO4J)
    assert all("elementId(n)" in q for q, _ in neo4j_exec.calls)

    falkor_exec = _fake_composite_execute()
    secret_scan_page(falkor_exec, "work", after="", limit=5, dialect=FALKOR)
    assert all("toString(id(n))" in q for q, _ in falkor_exec.calls)


def test_evidence_secret_in_kind_is_counted_under_evidence() -> None:
    evidence = [
        {"uuid": "e1", "scan_element_id": "1", "labels": ["Evidence"], "type": None,
         "kind": f"key {AWS}", "note": "clean"},
    ]
    report = scan_namespace(_fake_composite_execute(evidence_rows=evidence), "work")
    data = report.to_dict()
    assert data["nodes_scanned"] == 1 and data["nodes_with_hits"] == 1
    assert {"memory_type": "Evidence", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert AWS not in json.dumps(data)


def test_entity_secret_in_type_is_counted_under_entity() -> None:
    nodes = [
        {"uuid": "n1", "scan_element_id": "1", "labels": ["Entity"], "type": f"key {AWS}",
         "content": "clean"},
    ]
    report = scan_namespace(_fake_composite_execute(node_rows=nodes), "work")
    data = report.to_dict()
    assert data["nodes_scanned"] == 1 and data["nodes_with_hits"] == 1
    assert {"memory_type": "Entity", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert AWS not in json.dumps(data)


def test_stored_type_outside_plain_label_pattern_falls_back_to_label() -> None:
    stored_types = ["password=hunter2pass", "user:hunter2pass@host", "x" * 65, 987654]
    nodes = [
        {"uuid": f"t{i}", "scan_element_id": str(i), "labels": ["Episodic"], "type": stored,
         "content": f"key {AWS}"}
        for i, stored in enumerate(stored_types, start=1)
    ]
    report = scan_namespace(_fake_composite_execute(node_rows=nodes), "work")
    data = report.to_dict()
    assert data["nodes_scanned"] == 4 and data["nodes_with_hits"] == 4
    assert {"memory_type": "Episodic", "kind": "AWS Access Key", "nodes": 4} in data["matches"]
    dumped = json.dumps(data)
    assert all(str(stored) not in dumped for stored in stored_types)


def test_ordinary_stored_type_is_still_echoed() -> None:
    stored_types = ["preference", "session_summary"]
    nodes = [
        {"uuid": f"t{i}", "scan_element_id": str(i), "labels": ["Entity"], "type": stored,
         "content": f"key {AWS}"}
        for i, stored in enumerate(stored_types, start=1)
    ]
    report = scan_namespace(_fake_composite_execute(node_rows=nodes), "work")
    data = report.to_dict()
    assert {"memory_type": "preference", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert {"memory_type": "session_summary", "kind": "AWS Access Key", "nodes": 1} in data["matches"]
    assert AWS not in json.dumps(data)


def test_cli_prints_no_secret_stored_in_kind_or_type(monkeypatch) -> None:
    from menhir.cli import app

    rows = [
        {"uuid": "c1", "labels": ["Entity"], "type": f"key {AWS}", "content": "clean",
         "summary": None, "name": "n", "text": None, "diff": None},
        {"uuid": "c2", "labels": ["Entity"], "type": "SEMANTIC", "content": "clean",
         "summary": None, "name": "n", "text": None, "diff": None, "kind": f"key {GH}"},
    ]

    class FakeNeo4j:
        def __init__(self, **_kw):
            self.execute = _fake_execute(rows)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

    monkeypatch.setattr("menhir.infrastructure.neo4j.Neo4jRepository", FakeNeo4j)
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda *a, **k: None)
    text = CliRunner().invoke(app, ["secrets", "scan", "--namespace", "work"])
    assert text.exit_code == 1
    assert "with_hits=2" in text.output
    assert AWS not in text.output and GH not in text.output
    as_json = CliRunner().invoke(app, ["secrets", "scan", "--namespace", "work", "--json"])
    assert json.loads(as_json.output)["nodes_with_hits"] == 2
    assert AWS not in as_json.output and GH not in as_json.output


def test_every_scan_query_projects_kind_and_type() -> None:
    from menhir.infrastructure.secret_scan_queries import SECRET_SCAN_QUERIES

    assert len(SECRET_SCAN_QUERIES) == 3
    for query in SECRET_SCAN_QUERIES:
        assert "n.kind AS kind" in query
        assert "n.type AS type" in query
        # Every scanned field must be projected, and no dangling comma before ORDER BY.
        assert all(f"n.{field} AS {field}" in query for field in secret_scan._TEXT_FIELDS)
        assert "n.fact AS fact\nORDER BY" in query
