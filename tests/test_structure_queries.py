"""Tests for infrastructure.structure_queries — Cypher writer for structural entities."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from menhir.infrastructure import structure_queries as structure_queries_module
from menhir.infrastructure.project_scanner import (
    CrossProjectRef,
    DirEntry,
    EndpointEntry,
    FileEntry,
    ImportEdge,
    ProjectScanResult,
    SymbolEntry,
    TestEdge,
)
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import IdentityClaim, StaleStructureScan


# ---------------------------------------------------------------------------
# Stub Neo4j
# ---------------------------------------------------------------------------


class RecordingNeo4j:
    """Records all Cypher calls for assertion."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        # For count-returning queries, return a plausible result
        if "count(r)" in query:
            return [{"cnt": 1}]
        if "RETURN count(p) AS updated" in query:
            return [{"updated": 1}]
        if "scan_fingerprint" in query and "RETURN" in query:
            return [{"fp": None}]
        return []


class MarkedFalkorStore:
    cypher_engine = "falkor"

    def __init__(self) -> None:
        self.execute = MagicMock(return_value=[])


def _compact_cypher(query: str) -> str:
    return " ".join(query.split())


def _make_scan(**overrides: Any) -> ProjectScanResult:
    defaults: dict[str, Any] = dict(
        name="test-project",
        root_path="/tmp/test-project",
        stack="python",
        description="A test project",
        directories=[DirEntry(rel_path="src"), DirEntry(rel_path="tests")],
        files=[
            FileEntry(rel_path="src/main.py", role="entrypoint"),
            FileEntry(rel_path="src/service.py", role="file"),
            FileEntry(rel_path="tests/test_service.py", role="test"),
        ],
        dependencies=["requests", "pydantic"],
        imports=[ImportEdge(source_path="src/service.py", target_path="src/main.py")],
        test_edges=[
            TestEdge(test_path="tests/test_service.py", source_path="src/service.py")
        ],
        endpoints=[
            EndpointEntry(
                name="GET /health", file_path="src/main.py", kind="http_route"
            )
        ],
        cross_project_refs=[
            CrossProjectRef(
                target_project="other-proj",
                mechanism="http",
                evidence="port 8080 in .env",
            )
        ],
        scan_fingerprint="abc123",
    )
    defaults.update(overrides)
    return ProjectScanResult(**defaults)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestStructureGraphWriter:
    def test_write_returns_counts(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        result = writer.write_project(scan, session_id="s1", user_id="u1")

        assert result["entities"] > 0
        assert result["edges"] > 0

    def test_project_entity_created(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        # Find the first call that contains MERGE (project entity MERGE)
        first_merge = next((q, p) for q, p in neo4j.calls if "MERGE" in q)
        first_query, first_params = first_merge
        assert "MERGE" in first_query
        assert first_params["sp"] == "test-project"
        assert first_params["spath"] == "."

    def test_project_entity_persists_the_raw_scanned_description(self):
        """PR #125 F4: `content` carries a display placeholder when the scanner read no
        description; the raw value is persisted separately so Beacon generation can refuse
        instead of publishing "python project" as the project's purpose."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_project(_make_scan(description=""), session_id="s1", user_id="u1")

        _, params = next((q, p) for q, p in neo4j.calls if "MERGE" in q)
        assert params["content"] == "python project"
        assert params["extra"]["indexed_description"] == ""

        neo4j = RecordingNeo4j()
        StructureGraphWriter(neo4j=neo4j).write_project(
            _make_scan(description="Grounded text"), session_id="s1", user_id="u1"
        )
        _, params = next((q, p) for q, p in neo4j.calls if "MERGE" in q)
        assert params["content"] == "Grounded text"
        assert params["extra"]["indexed_description"] == "Grounded text"

    def test_overview_distinguishes_unrecorded_from_empty_indexed_description(self):
        def overview_for(indexed_description):
            neo4j = MagicMock()
            neo4j.execute.side_effect = [
                [{"raw_entities": [], "raw_edges": [], "description": "python project",
                  "stack": "python", "indexed_description": indexed_description}],
                [],  # get_project_coverage
                [],  # query_contained_repos
            ]
            return StructureGraphWriter(neo4j=neo4j).query_overview("p")

        assert overview_for(None)["indexed_description"] is None
        assert overview_for("")["indexed_description"] == ""
        assert overview_for("Grounded")["indexed_description"] == "Grounded"
        assert overview_for(None)["description"] == "python project"

    def test_directory_entities_batched(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        # Find the UNWIND query for directories
        dir_calls = [
            (q, p)
            for q, p in neo4j.calls
            if "UNWIND" in q
            and "rows" in p
            and p["rows"]
            and any(r.get("structure_role") == "directory" for r in p["rows"])
        ]
        assert len(dir_calls) == 1
        assert len(dir_calls[0][1]["rows"]) == 2  # src, tests

    def test_file_entities_batched(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        file_calls = [
            (q, p)
            for q, p in neo4j.calls
            if "UNWIND" in q
            and "rows" in p
            and p["rows"]
            and any(
                r.get("structure_role") in ("entrypoint", "file", "test")
                for r in p["rows"]
            )
        ]
        assert len(file_calls) == 1
        assert len(file_calls[0][1]["rows"]) == 3

    def test_dependency_entities(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        dep_calls = [
            (q, p)
            for q, p in neo4j.calls
            if "UNWIND" in q
            and "rows" in p
            and p["rows"]
            and any(r.get("structure_role") == "dependency" for r in p["rows"])
        ]
        assert len(dep_calls) == 1
        dep_names = {r["name"] for r in dep_calls[0][1]["rows"]}
        assert dep_names == {"requests", "pydantic"}

    def test_endpoint_entities(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        ep_calls = [
            (q, p)
            for q, p in neo4j.calls
            if "UNWIND" in q
            and "rows" in p
            and p["rows"]
            and any(r.get("structure_role") == "endpoint" for r in p["rows"])
        ]
        assert len(ep_calls) == 1
        assert ep_calls[0][1]["rows"][0]["name"] == "GET /health"

    def test_every_structural_batch_row_carries_the_settled_project_id(self):
        """Every entity-writing shape carries an id, including non-row MERGEs."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            project_id="project-id-1",
            symbols=[
                SymbolEntry(
                    file_path="src/service.py",
                    name="serve",
                    kind="function",
                    line_no=10,
                    signature="def serve()",
                    docstring="",
                    parent="",
                )
            ],
            nested_repos=[SimpleNamespace(name="nested-proj", rel_path="nested")],
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        batches = [
            params["rows"]
            for _, params in neo4j.calls
            if params.get("rows")
            and any(row.get("structure_role") is not None for row in params["rows"])
        ]
        assert batches
        assert {row["structure_role"] for rows in batches for row in rows} >= {
            "directory",
            "entrypoint",
            "dependency",
            "endpoint",
            "symbol",
        }
        assert all(
            row.get("structure_project_id") == "project-id-1"
            for rows in batches
            for row in rows
        )

        singleton_merges = [
            (query, params)
            for query, params in neo4j.calls
            if params.get("sp") == "test-project" and params.get("spath") == "."
        ]
        assert len(singleton_merges) == 1
        assert singleton_merges[0][1]["spid"] == "project-id-1"

        inferred_target_merges = [
            (query, params)
            for query, params in neo4j.calls
            if params.get("target_project_id")
        ]
        assert {params["target_name"] for _, params in inferred_target_merges} == {
            "other-proj",
            "nested-proj",
        }
        assert (
            len({params["target_project_id"] for _, params in inferred_target_merges})
            == 2
        )
        assert all(
            "MERGE (target:Entity { structure_project_id: $target_project_id, "
            "structure_path: '.' })"
            in _compact_cypher(query)
            and "MERGE (target:Entity {structure_project: $target_name" not in query
            and "coalesce( target.structure_project_id, $target_project_id )"
            in _compact_cypher(query)
            and "target.identity_source = coalesce(target.identity_source, 'inferred')"
            in query
            for query, _ in inferred_target_merges
        )

    def test_contains_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        contains_calls = [
            (q, p) for q, p in neo4j.calls if "CONTAINS" in q and "edges" in p
        ]
        assert len(contains_calls) == 1
        edges = contains_calls[0][1]["edges"]
        # Should have dir containment + file containment edges
        assert len(edges) >= 4  # 2 dirs + at least 2 files with parents

    def test_depends_on_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        dep_calls = [
            (q, p) for q, p in neo4j.calls if "DEPENDS_ON" in q and "edges" in p
        ]
        assert len(dep_calls) == 1
        assert len(dep_calls[0][1]["edges"]) == 2

    def test_tests_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        test_calls = [(q, p) for q, p in neo4j.calls if "TESTS" in q and "edges" in p]
        assert len(test_calls) == 1
        assert test_calls[0][1]["edges"][0]["source_path"] == "tests/test_service.py"

    def test_imports_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        import_calls = [
            (q, p) for q, p in neo4j.calls if "IMPORTS" in q and "edges" in p
        ]
        assert len(import_calls) == 1
        assert import_calls[0][1]["edges"][0]["source_path"] == "src/service.py"

    def test_exposes_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        exposes_calls = [
            (q, p) for q, p in neo4j.calls if "EXPOSES" in q and "edges" in p
        ]
        assert len(exposes_calls) == 1
        assert (
            exposes_calls[0][1]["edges"][0]["target_path"]
            == "endpoint:src/main.py:GET /health"
        )

    def test_same_route_in_two_files_writes_two_endpoint_nodes(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            endpoints=[
                EndpointEntry(name="GET /", file_path="a/app.py", kind="http_route"),
                EndpointEntry(name="GET /", file_path="b/app.py", kind="http_route"),
            ]
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        ep_rows = [
            row
            for _, p in neo4j.calls
            for row in p.get("rows", [])
            if row.get("structure_role") == "endpoint"
        ]
        assert [r["structure_path"] for r in ep_rows] == [
            "endpoint:a/app.py:GET /",
            "endpoint:b/app.py:GET /",
        ]
        assert [r["name"] for r in ep_rows] == ["GET /", "GET /"]
        assert [r["content"] for r in ep_rows] == [
            "http_route: GET / in a/app.py",
            "http_route: GET / in b/app.py",
        ]

    def test_complete_scan_prunes_old_route_only_endpoint_key(self):
        """The endpoint prune keeps ONLY the per-file keys, so a legacy `endpoint:GET /health`
        node (the old key) is outside the keep list and is deleted by the complete scan."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_project(_make_scan(), session_id="s1", user_id="u1")

        prunes = [
            (q, p)
            for q, p in neo4j.calls
            if p.get("role") == "endpoint" and "keep" in p
        ]
        assert len(prunes) == 1
        q, params = prunes[0]
        assert params["keep"] == ["endpoint:src/main.py:GET /health"]
        assert "endpoint:GET /health" not in params["keep"]
        assert "NOT" in q and "$keep" in q and "DETACH DELETE" in q

    def test_query_linked_memories_orders_by_aggregated_last_accessed(self):
        class _QueryNeo4j(RecordingNeo4j):
            def execute(
                self, query: str, params: dict[str, Any] | None = None
            ) -> list[dict[str, Any]]:
                self.calls.append((query, params or {}))
                return [
                    {
                        "uuid": "mem-1",
                        "name": "Memory 1",
                        "preview": "preview",
                        "linked_file": "src/main.py",
                        "anchor_source": "import",
                        "last_accessed": "2026-04-01T00:00:00+00:00",
                    }
                ]

        neo4j = _QueryNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        result = writer.query_linked_memories("test-project", ["src/main.py"], limit=5)

        assert result == [
            {
                "uuid": "mem-1",
                "name": "Memory 1",
                "preview": "preview",
                "linked_file": "src/main.py",
                "anchor_source": "import",
            }
        ]
        query, params = neo4j.calls[0]
        assert "max(sem.last_accessed) AS last_accessed" in query
        assert "ORDER BY last_accessed DESC" in query
        assert params == {"p": "test-project", "paths": ["src/main.py"], "limit": 5}

    def test_calls_edges(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        calls_calls = [(q, p) for q, p in neo4j.calls if "CALLS" in q and "MERGE" in q]
        assert len(calls_calls) == 1
        query, params = calls_calls[0]
        assert params["target_name"] == "other-proj"
        assert params["target_project_id"] == "fbe4174e-b2c8-5263-a189-55cd0e965389"
        compact = _compact_cypher(query)
        assert (
            "MERGE (target:Entity { structure_project_id: $target_project_id, "
            "structure_path: '.' })" in compact
        )
        assert "MERGE (target:Entity {structure_project: $target_name" not in query
        assert "target.identity_source = 'inferred'" in query
        assert "coalesce( target.structure_project_id, $target_project_id )" in compact

    def test_contains_repo_target_merge_stamps_an_inferred_identity(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            cross_project_refs=[],
            nested_repos=[
                SimpleNamespace(name="nested-proj", rel_path="packages/nested")
            ],
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        repo_calls = [
            (q, p)
            for q, p in neo4j.calls
            if "CONTAINS_REPO" in q and p.get("target_project_id")
        ]
        assert len(repo_calls) == 1
        query, params = repo_calls[0]
        assert params["target_name"] == "nested-proj"
        assert params["target_project_id"] == "4a6a8cb0-24e8-5b45-b875-93551a898cf9"
        compact = _compact_cypher(query)
        assert (
            "MERGE (target:Entity { structure_project_id: $target_project_id, "
            "structure_path: '.' })" in compact
        )
        assert "MERGE (target:Entity {structure_project: $target_name" not in query
        assert "target.identity_source = 'inferred'" in query
        assert "coalesce( target.structure_project_id, $target_project_id )" in compact

    def test_contains_repo_edge_is_keyed_on_rel_path(self):
        """The child is found by basename, so a/utils and b/utils share one target node; an edge
        keyed on the pair alone would collapse the two containments into one."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            nested_repos=[
                SimpleNamespace(name="utils", rel_path="a/utils"),
                SimpleNamespace(name="utils", rel_path="b/utils"),
            ],
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        repo_calls = [
            (q, p) for q, p in neo4j.calls if "MERGE (source)-[r:CONTAINS_REPO" in q
        ]
        assert [p["rel_path"] for _, p in repo_calls] == ["a/utils", "b/utils"]
        for query, _ in repo_calls:
            assert (
                "MERGE (source)-[r:CONTAINS_REPO {rel_path: $rel_path}]->(target)"
                in query
            )
            assert "ON MATCH" not in query

    def test_both_inferred_writers_share_one_stable_name_scoped_allocator(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            cross_project_refs=[
                CrossProjectRef(
                    target_project="shared-target",
                    mechanism="http",
                    evidence="shared endpoint",
                )
            ],
            nested_repos=[
                SimpleNamespace(name="shared-target", rel_path="packages/shared")
            ],
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        inferred = [
            (query, params)
            for query, params in neo4j.calls
            if params.get("target_name") == "shared-target"
        ]
        assert len(inferred) == 2
        expected = structure_queries_module._inferred_project_id("shared-target")
        assert expected == "93d5a12d-9e49-5582-83e8-02611b262a92"
        assert [params["target_project_id"] for _, params in inferred] == [
            expected,
            expected,
        ]
        assert all(
            "MERGE (target:Entity { structure_project_id: $target_project_id, "
            "structure_path: '.' })" in _compact_cypher(query)
            for query, _ in inferred
        )

    def test_empty_scan(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            directories=[],
            files=[],
            dependencies=[],
            imports=[],
            test_edges=[],
            endpoints=[],
            cross_project_refs=[],
        )

        result = writer.write_project(scan, session_id="s1", user_id="u1")

        # Should still create the project entity
        assert result["entities"] == 1
        assert result["edges"] == 0

    def test_get_scan_fingerprint_none(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        assert writer.get_scan_fingerprint("nonexistent") is None

    def test_get_scan_fingerprint_found(self):
        neo4j = MagicMock()
        neo4j.execute.return_value = [{"fp": "abc123"}]
        writer = StructureGraphWriter(neo4j=neo4j)
        assert writer.get_scan_fingerprint("myproj") == "abc123"

    def test_beacon_evidence_guard_uses_project_identity_writer_state(self):
        neo4j = MagicMock()
        neo4j.execute.return_value = [{
            "root_path": "/srv/project",
            "scan_fingerprint": "fp-1",
            "files_discovered": 5,
            "files_eligible": 4,
            "files_indexed": 4,
            "partial_index": False,
            "project_id": "project-id-1",
            "identity_known": True,
            "active_writers": ["writer-live"],
            "writer_revision": "writer-prior",
        }]
        writer = StructureGraphWriter(neo4j=neo4j)

        guard = writer.get_beacon_evidence_guard("myproj")

        assert guard == {
            "project_known": True,
            "ambiguous": False,
            "identity_state": "bound",
            "remote": False,
            "root_path": "/srv/project",
            "scan_fingerprint": "fp-1",
            "files_discovered": 5,
            "files_eligible": 4,
            "files_indexed": 4,
            "partial_index": False,
            "function_folders": (),
            "filled_folders": (),
            "project_id": "project-id-1",
            "identity_known": True,
            "active_writers": ("writer-live",),
            "writer_revision": "writer-prior",
        }
        query = neo4j.execute.call_args.args[0]
        assert "active_writers" in query and "last_structure_writer_id" in query

    def test_idempotent_merge(self):
        """Running write_project twice should use MERGE (not CREATE)."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan()

        writer.write_project(scan, session_id="s1", user_id="u1")

        # Verify all entity queries use MERGE
        for query, _ in neo4j.calls:
            if "RETURN count(p) AS updated" in query:
                continue  # completion marker updates the project merged above
            if "'removed_file'" in query:
                continue  # retire and collect only change rows an earlier scan merged (#910)
            if "SET dep.proof_state" in query:
                # Retirement invalidates existing callers and cannot create any entity.
                assert "DETACH DELETE sym" in query and "CREATE" not in query
                continue
            if "Entity" in query and ("SET" in query or "CREATE" in query):
                assert "MERGE" in query, f"Expected MERGE in: {query[:80]}"


def test_falkor_dialect_preserves_indexed_binding_guard() -> None:
    store = MarkedFalkorStore()
    writer = StructureGraphWriter(store)
    claim = IdentityClaim(project_id="project-id", root_key="checkout", generation=3, host="host")
    binding = ("project", "fingerprint", "commit", "repository", False)

    with pytest.raises(StaleStructureScan, match="scan generation must be positive"):
        writer.refresh_indexed_binding(*binding, project_id=claim.project_id, claim=claim)
    store.execute.assert_not_called()

    with pytest.raises(StaleStructureScan, match="identity or scan generation changed"):
        writer.refresh_indexed_binding(*binding, project_id=claim.project_id, claim=claim, scan_generation=5)
    # The first statement is the combined guard: identity CAS and name ownership are evaluated
    # in the SAME statement as the write. A later call is only the owner diagnostic lookup.
    query, params = store.execute.call_args_list[0].args
    assert "MATCH (p:ProjectIdentity {project_id: $project_id})" in query
    assert "n.scan_fingerprint = $fingerprint" in query
    assert params["identity_generation"] == claim.generation
    assert params["scan_generation"] == 5
    assert "rival_owners = 0" in query
    assert "OPTIONAL MATCH (owner:Entity {structure_project: $structure_name" in query
    assert query.index("p.claim_generation") < query.index("rival_owners") < query.index("CALL {")
    assert params["structure_name"] == "project"
    # guard, owner lookup, rename lookup (this checkout already indexed under another name)
    assert len(store.execute.call_args_list) == 3
    assert "rival.project_id AS id" in store.execute.call_args_list[1].args[0]

    store.execute.return_value = [{"updated": 1}]
    assert writer.refresh_indexed_binding(*binding, project_id=claim.project_id, claim=claim, scan_generation=5)


class TestWriteDocument:
    def test_falkor_dialect_preserves_document_claim_guard(self) -> None:
        store = MarkedFalkorStore()
        writer = StructureGraphWriter(store)
        document = {
            "file_path": "/project/DESIGN.md",
            "content": "Design notes",
            "project": "project",
            "structure_path": "DESIGN.md",
            "structure_project_id": "project-id",
            "session_id": "session",
            "user_id": "user",
        }

        with pytest.raises(StaleStructureScan, match="requires the target project's identity claim"):
            writer.write_document(**document)
        store.execute.assert_not_called()

        claim = IdentityClaim(project_id="project-id", root_key="checkout", generation=3, host="host")
        with pytest.raises(StaleStructureScan, match="identity changed"):
            writer.write_document(**document, claim=claim)
        query, params = store.execute.call_args_list[0].args
        assert "MATCH (p:ProjectIdentity {project_id: $project_id})" in query
        assert params["root_key"] == claim.root_key
        assert params["identity_generation"] == claim.generation
        assert params["scan_generation"] is None

        store.execute.return_value = [{"uuid": "document-uuid"}]
        writer.write_document(**document, claim=claim)

    def test_write_document_refuses_an_absent_project_id(self):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        with pytest.raises(ValueError, match="no structure_project_id"):
            writer.write_document(
                "/abs/path/to/DESIGN.md",
                "content",
                project="proj",
                structure_path="/abs/path/to/DESIGN.md",
                structure_project_id="",
                session_id="s1",
                user_id="u1",
            )

        assert neo4j.calls == []

    def test_write_document_issues_merge(self):
        """write_document should issue a MERGE with structure_role='document'."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_document(
            "/abs/path/to/DESIGN.md",
            "# Design doc content",
            project="cth.mcp.memory",
            structure_path="/abs/path/to/DESIGN.md",
            structure_project_id="project-id-1",
            session_id="s1",
            user_id="u1",
        )

        merge_calls = [(q, p) for q, p in neo4j.calls if "MERGE" in q]
        assert len(merge_calls) == 1
        assert "ProjectIdentity" not in merge_calls[0][0]
        params = merge_calls[0][1]
        assert params["sp"] == "cth.mcp.memory"
        assert params["spath"] == "/abs/path/to/DESIGN.md"
        assert params["role"] == "document"
        assert params["spid"] == "project-id-1"
        assert params["props"]["structure_project_id"] == "project-id-1"

    def test_write_document_stores_root_path(self):
        """Extra dict must include root_path pointing to the original file."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_document(
            "/abs/path/to/DESIGN.md",
            "content",
            project="cth.mcp.memory",
            structure_path="/abs/path/to/DESIGN.md",
            structure_project_id="project-id-1",
            session_id="s1",
            user_id="u1",
        )

        merge_calls = [(q, p) for q, p in neo4j.calls if "MERGE" in q]
        extra = merge_calls[0][1].get("extra", {})
        assert extra.get("root_path") == "/abs/path/to/DESIGN.md"
        assert extra.get("source") == "document-ingest"

    def test_write_document_name_is_filename(self):
        """Entity name should be the basename of the file path."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_document(
            "/some/dir/README.md",
            "content",
            project="myproj",
            structure_path="/some/dir/README.md",
            structure_project_id="project-id-1",
            session_id="s1",
            user_id="u1",
        )

        merge_calls = [(q, p) for q, p in neo4j.calls if "MERGE" in q]
        assert merge_calls[0][1]["name"] == "README.md"

    def test_two_docs_same_name_different_dirs_separate_nodes(self):
        """Same filename in different directories must produce distinct structure_paths."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.write_document(
            "/proj/docs/README.md",
            "docs content",
            project="myproj",
            structure_path="/proj/docs/README.md",
            structure_project_id="project-id-1",
            session_id="s1",
            user_id="u1",
        )
        writer.write_document(
            "/proj/api/README.md",
            "api content",
            project="myproj",
            structure_path="/proj/api/README.md",
            structure_project_id="project-id-1",
            session_id="s1",
            user_id="u1",
        )

        merge_calls = [(q, p) for q, p in neo4j.calls if "MERGE" in q]
        paths = [p["spath"] for _, p in merge_calls]
        assert paths[0] != paths[1]


class TestQueryDocuments:
    def test_query_documents_no_filter(self):
        """query_documents should issue a MATCH for structure_role='document'."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        result = writer.query_documents("cth.mcp.memory")

        assert isinstance(result, list)
        match_calls = [(q, p) for q, p in neo4j.calls if "document" in q and "$p" in q]
        assert len(match_calls) == 1
        assert match_calls[0][1]["p"] == "cth.mcp.memory"

    def test_query_documents_with_path_filter(self):
        """path_filter should be forwarded as $prefix in the Cypher query."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)

        writer.query_documents("cth.mcp.memory", path_filter="/some/dir")

        match_calls = [
            (q, p) for q, p in neo4j.calls if "document" in q and "$prefix" in q
        ]
        assert len(match_calls) == 1
        assert match_calls[0][1]["prefix"] == "/some/dir"

    def test_unset_properties_are_omitted_not_stringified(self):
        """PR #125 F1: a scanner-indexed document has no document_type property.

        Neo4j returns the unset property as a present key with value None. Stringifying it gave
        the truthy "None", which every downstream `or "generic"` fallback let through, so
        generated Beacon manifests published `role: None`.
        """
        neo4j = MagicMock()
        neo4j.execute.return_value = [
            {
                "name": "architecture.md",
                "path": ".agent/architecture.md",
                "description": None,
                "root_path": None,
                "doc_type": None,
            }
        ]
        writer = StructureGraphWriter(neo4j=neo4j)

        [row] = writer.query_documents("p")

        assert row == {"name": "architecture.md", "path": ".agent/architecture.md"}
        assert "None" not in row.values()

    def test_set_document_type_is_returned(self):
        neo4j = MagicMock()
        neo4j.execute.return_value = [
            {
                "name": "ref.md",
                "path": "/abs/ref.md",
                "description": "excerpt",
                "root_path": "/abs/ref.md",
                "doc_type": "reference_article",
            }
        ]
        writer = StructureGraphWriter(neo4j=neo4j)

        [row] = writer.query_documents("p")

        assert row["doc_type"] == "reference_article"
        assert row["root_path"] == "/abs/ref.md"
        assert row["description"] == "excerpt"


class TestIncrementalDiffAndHeat:
    """Tests for per-file mtime incremental diff and heat tracking."""

    def _calls_matching(
        self, neo4j: RecordingNeo4j, fragment: str
    ) -> list[tuple[str, dict]]:
        return [(q, p) for q, p in neo4j.calls if fragment in q]

    def test_first_scan_no_heat_increment(self):
        """First scan: get_file_mtimes returns empty → changed_paths=None → _increment_heat not called."""
        neo4j = RecordingNeo4j()  # returns [] for all queries → empty stored mtimes
        writer = StructureGraphWriter(neo4j=neo4j)
        writer.write_project(_make_scan(), session_id="s1", user_id="u1")

        heat_calls = self._calls_matching(neo4j, "hot_count")
        # ON CREATE SET includes hot_count = 0, but no standalone increment query
        increment_calls = [
            c for c in heat_calls if "coalesce(n.hot_count, 0) + 1" in c[0]
        ]
        assert increment_calls == [], "First scan must not increment hot_count"

    def test_incremental_scan_increments_heat_for_changed_files(self):
        """Re-scan with changed files: _increment_heat called with changed paths only."""
        neo4j = MagicMock()
        # src/main.py mtime differs (100 → 999); src/service.py unchanged (200 → 200)
        neo4j.execute.side_effect = lambda query, params=None: (
            [
                {"path": "src/main.py", "mtime": 100.0},
                {"path": "src/service.py", "mtime": 200.0},
            ]
            if "file_mtime IS NOT NULL" in query
            else [{"updated": 1}]
            if "RETURN count(p) AS updated" in query
            else [{"cnt": 1}]
            if "count(r)" in query
            else []
        )

        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            files=[
                FileEntry(
                    rel_path="src/main.py", role="entrypoint", file_mtime=999.0
                ),  # changed
                FileEntry(
                    rel_path="src/service.py", role="file", file_mtime=200.0
                ),  # unchanged
            ]
        )
        writer.write_project(scan, session_id="s1", user_id="u1")

        # Find the _increment_heat Cypher call (contains "+ 1")
        heat_calls = [c for c in neo4j.execute.call_args_list if "+ 1" in c.args[0]]
        assert len(heat_calls) == 1
        paths = heat_calls[0].args[1]["paths"]
        assert "src/main.py" in paths
        assert "src/service.py" not in paths

    def test_incremental_scan_no_changes_skips_heat(self):
        """Re-scan with no changed files: changed_paths is empty set → _increment_heat not called."""
        neo4j = MagicMock()
        # Return identical mtimes for all files
        neo4j.execute.side_effect = lambda query, params=None: (
            [
                {"path": "src/main.py", "mtime": 100.0},
                {"path": "src/service.py", "mtime": 200.0},
            ]
            if "file_mtime IS NOT NULL" in query
            else [{"updated": 1}]
            if "RETURN count(p) AS updated" in query
            else [{"cnt": 1}]
            if "count(r)" in query
            else []
        )

        writer = StructureGraphWriter(neo4j=neo4j)
        scan = _make_scan(
            files=[
                FileEntry(rel_path="src/main.py", role="entrypoint", file_mtime=100.0),
                FileEntry(rel_path="src/service.py", role="file", file_mtime=200.0),
            ]
        )
        writer.write_project(scan, session_id="s1", user_id="u1")

        heat_increment_calls = [
            c
            for c in neo4j.execute.call_args_list
            if "hot_count" in str(c) and "+ 1" in str(c)
        ]
        assert heat_increment_calls == [], (
            "No changes → hot_count must not be incremented"
        )

    def test_query_files_includes_hot_count_when_nonzero(self):
        """query_files returns hot_count key only when value > 0."""
        neo4j = MagicMock()
        neo4j.execute.return_value = [
            {
                "path": "src/hot.py",
                "role": "file",
                "description": "hot file",
                "hot_count": 5,
            },
            {
                "path": "src/cold.py",
                "role": "file",
                "description": "cold file",
                "hot_count": 0,
            },
        ]
        writer = StructureGraphWriter(neo4j=neo4j)
        result = writer.query_files("proj")

        hot = next(r for r in result if r["path"] == "src/hot.py")
        cold = next(r for r in result if r["path"] == "src/cold.py")
        assert hot["hot_count"] == 5
        assert "hot_count" not in cold

    def test_query_files_cypher_includes_hot_count(self):
        """query_files Cypher selects hot_count from the graph."""
        neo4j = MagicMock()
        neo4j.execute.return_value = []
        writer = StructureGraphWriter(neo4j=neo4j)
        writer.query_files("proj")

        query = neo4j.execute.call_args[0][0]
        assert "hot_count" in query

    def test_merge_entities_batch_initializes_hot_count(self):
        """_merge_entities_batch ON CREATE SET includes hot_count = 0."""
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        writer.write_project(_make_scan(), session_id="s1", user_id="u1")

        batch_queries = [
            q for q, _ in neo4j.calls if "UNWIND $rows" in q and "hot_count" in q
        ]
        assert batch_queries, "File batch MERGE must initialize hot_count"
        assert "hot_count = 0" in batch_queries[0]

    def test_large_batches_are_sent_in_bounded_statements(self, monkeypatch):
        """#1487: one parameter list for every symbol of a large project exhausts a small heap."""
        scan = _make_scan()
        assert len(scan.files) > 1
        whole, chunked = RecordingNeo4j(), RecordingNeo4j()
        StructureGraphWriter(neo4j=whole).write_project(scan, session_id="s1", user_id="u1")
        monkeypatch.setattr(StructureGraphWriter, "_rows_per_statement", 1)
        StructureGraphWriter(neo4j=chunked).write_project(scan, session_id="s1", user_id="u1")

        def rows(recorded, key):
            return [params[key] for _, params in recorded.calls if key in params]

        assert all(len(batch) == 1 for key in ("rows", "edges") for batch in rows(chunked, key))
        for key, fields in (("rows", ("structure_path",)), ("edges", ("source_path", "target_path"))):
            sent, expected = (
                [tuple(row[f] for f in fields) for batch in rows(recorded, key) for row in batch]
                for recorded in (chunked, whole)
            )
            assert sent == expected and expected


# ---------------------------------------------------------------------------
# Caller path normalization
# ---------------------------------------------------------------------------


def test_normalize_structure_path_matches_stored_spelling():
    """Stored paths are forward-slashed and repo-relative; callers pass input verbatim.

    Without normalization a Windows-style or dot-prefixed path misses the exact-match
    lookup and is reported as un-indexed -- a false refusal for a file that is present.
    """
    from menhir.infrastructure.structure_queries import _normalize_structure_path

    for variant in (
        "src/a.py",
        "./src/a.py",
        r"src\a.py",
        r".\src\a.py",
        "/src/a.py",
        "src/a.py ",
    ):
        assert _normalize_structure_path(variant) == "src/a.py", variant


# ---------------------------------------------------------------------------
# Stale entity pruning
#
# Files are pruned off the stored-mtime diff; directories and endpoints carry no mtime and
# had no pruning path at all, so they accumulated forever. The archolith umbrella kept 7,103
# directory entities and 102 endpoints after dropping from 1,977 indexed files to 8.
# ---------------------------------------------------------------------------


class TestStalePruning:
    def _writer(self):
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        neo = RecordingNeo4j()
        return StructureGraphWriter(neo), neo

    def test_stale_directories_are_deleted(self):
        writer, neo = self._writer()

        writer._delete_stale_directories("p", ["src", "src/app"])

        q, params = neo.calls[-1]
        assert "structure_role: 'directory'" in q
        assert "NOT (d.structure_path IN $keep)" in q
        assert "DETACH DELETE" in q
        assert params["keep"] == ["src", "src/app"]
        assert params["project"] == "p"

    def test_empty_keep_list_deletes_nothing(self):
        """A scan finding no directories is indistinguishable from one that failed to
        populate them. Wiping the whole tree on an empty list is not worth the risk."""
        writer, neo = self._writer()

        assert writer._delete_stale_directories("p", []) == 0
        assert neo.calls == [], "must not issue a delete at all"

    def test_stale_endpoints_are_deleted_by_role(self):
        writer, neo = self._writer()

        writer._delete_stale_role_entities("p", "endpoint", ["endpoint:a"])

        q, params = neo.calls[-1]
        assert "structure_role: $role" in q
        assert params["role"] == "endpoint"
        assert params["keep"] == ["endpoint:a"]

    def test_empty_keep_list_deletes_every_entity_of_that_role(self):
        """Zero must be expressible: a complete scan that finds no endpoints means none.

        This inverts the previous contract. Guarding on an empty keep-list made "this project
        exposes nothing" unreachable, so the archolith umbrella kept 102 endpoints belonging to
        nested repos it had stopped indexing. Truncation is now handled by the caller, which
        skips the prune entirely while `partial_index` is true -- see the gate tests below.
        """
        writer, neo = self._writer()

        writer._delete_stale_role_entities("p", "endpoint", [])

        q, params = neo.calls[-1]
        # #99 moved the project key from the MATCH map into the WHERE, so the path predicate is
        # now a conjunct rather than the first clause. The contract under test is unchanged: an
        # empty keep-list reaches the query instead of short-circuiting.
        assert "NOT (n.structure_path IN $keep)" in q
        assert params["keep"] == []
        assert params["role"] == "endpoint"

    def test_stale_files_pruned_across_all_four_roles_at_once(self):
        """A path may change role between scans; pruning role-by-role would delete it."""
        writer, neo = self._writer()

        writer._delete_stale_role_entities_multi(
            "p", ["file", "entrypoint", "config", "test"], ["a.py"]
        )

        assert len(neo.calls) == 2
        sym_delete, retire = neo.calls
        for q, params in neo.calls:
            assert "n.structure_role IN $roles" in q
            assert params["roles"] == ["file", "entrypoint", "config", "test"]
            assert params["keep"] == ["a.py"]
        assert "sym" in sym_delete[0] and "DETACH DELETE sym" in sym_delete[0], (
            "orphaned symbols must go with the file"
        )
        assert "removed_file" in retire[0] and "DELETE r" in retire[0]
        assert "DETACH DELETE n" not in retire[0]

    def test_multi_role_prune_respects_empty_keep_list(self):
        writer, neo = self._writer()

        assert writer._delete_stale_role_entities_multi("p", ["file"], []) == 0
        assert neo.calls == []


class TestTruncatedScanNeverPrunesFiles:
    """The guard that keeps a capacity limit from becoming data loss.

    Unlike directories, files are subject to `_MAX_KEY_FILES`. When the cap binds,
    `scan.files` is a truncated view — a set-difference against it would delete every
    eligible file the cap happened to drop.
    """

    def _writer(self):
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        neo = RecordingNeo4j()
        return StructureGraphWriter(neo), neo

    def test_partial_scan_issues_no_file_prune(self):
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=100,
            files_eligible=100,
            files_indexed=1,  # cap bound hard
        )
        assert scan.partial_index is True

        writer.write_project(scan, session_id="s", user_id="u")

        prunes = [
            q
            for q, _ in neo.calls
            if "structure_role IN $roles" in q and "DETACH DELETE" in q
        ]
        assert prunes == [], "a truncated scan must never prune files"

    def test_complete_scan_does_prune_files(self):
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
        )
        assert scan.partial_index is False

        writer.write_project(scan, session_id="s", user_id="u")

        prunes = [
            q
            for q, _ in neo.calls
            if "structure_role IN $roles" in q and "DETACH DELETE" in q
        ]
        assert len(prunes) == 1

    def test_partial_scan_prunes_neither_endpoints_nor_dependencies(self):
        """Endpoints derive from scan.files, so the cap truncates them the same way."""
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=100,
            files_eligible=100,
            files_indexed=1,
        )
        assert scan.partial_index is True

        writer.write_project(scan, session_id="s", user_id="u")

        role_prunes = [
            params.get("role")
            for q, params in neo.calls
            if "structure_role: $role" in q and "DETACH DELETE" in q
        ]
        assert role_prunes == [], (
            "a truncated scan must not prune endpoints or dependencies"
        )

    def test_complete_scan_prunes_endpoints_and_dependencies(self):
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
        )
        assert scan.partial_index is False

        writer.write_project(scan, session_id="s", user_id="u")

        role_prunes = {
            params.get("role")
            for q, params in neo.calls
            if "structure_role: $role" in q and "DETACH DELETE" in q
        }
        assert role_prunes == {"endpoint", "dependency"}

    def test_complete_scan_prunes_scanner_documents_but_never_ingested_ones(self):
        """PR #125 F5: the `document` role the scanner writes for `.agent` orientation docs
        was never pruned, so a deleted `.agent/architecture.md` lived in the graph forever.

        #910: scanner documents are now retired instead of DETACH DELETEd.
        """
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[
                FileEntry(rel_path="a.py", role="file", description=""),
                FileEntry(rel_path=".agent/README.md", role="document", description=""),
            ],
            files_discovered=2,
            files_eligible=2,
            files_indexed=2,
        )
        assert scan.partial_index is False

        writer.write_project(scan, session_id="s", user_id="u")

        doc_prunes = [
            (q, params)
            for q, params in neo.calls
            if "n.structure_role = $role" in q and params.get("role") == "document"
        ]
        assert len(doc_prunes) >= 1
        for q, params in doc_prunes:
            assert params["keep"] == [".agent/README.md"]
            # Only the scanner's own documents: ingest_document rows carry
            # source='document-ingest' and must survive every rescan.
            assert "n.source = $source" in q
            assert params["source"] == "project-scan"
        assert any("removed_file" in q for q, _ in doc_prunes)
        assert not any("DETACH DELETE n" in q for q, _ in doc_prunes)

    def test_complete_scan_with_no_documents_prunes_every_scanner_document(self):
        """Zero must be expressible: a project that removed its whole `.agent` set."""
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
        )

        writer.write_project(scan, session_id="s", user_id="u")

        doc_prunes = [
            (q, params)
            for q, params in neo.calls
            if "n.structure_role = $role" in q and params.get("role") == "document"
        ]
        assert doc_prunes
        assert all(params["keep"] == [] for _, params in doc_prunes)

    def test_partial_scan_never_prunes_scanner_documents(self):
        from menhir.infrastructure.project_scanner import FileEntry

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path=".agent/README.md", role="document", description="")],
            files_discovered=100,
            files_eligible=100,
            files_indexed=1,
        )
        assert scan.partial_index is True

        writer.write_project(scan, session_id="s", user_id="u")

        assert not [
            q for q, params in neo.calls
            if "DETACH DELETE" in q and params.get("role") == "document"
        ]

    def test_contains_repo_edges_are_pruned_to_the_current_scan(self):
        """The umbrella's own edge must go when a sub-repo leaves; the child project stays."""
        from menhir.infrastructure.project_scanner import FileEntry, NestedRepo

        writer, neo = self._writer()
        scan = _make_scan(
            files=[FileEntry(rel_path="a.py", role="file", description="")],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
            nested_repos=[NestedRepo(rel_path="sub-a", name="sub-a")],
        )

        writer.write_project(scan, session_id="s", user_id="u")

        prunes = [
            (q, params)
            for q, params in neo.calls
            if "[r:CONTAINS_REPO]" in q and "DELETE r" in q
        ]
        assert len(prunes) == 1
        q, params = prunes[0]
        assert params["keep"] == ["sub-a"]
        assert "DETACH DELETE" not in q, (
            "must delete the edge only, never the child project"
        )


class TestRetireRemovedFiles:
    """#910: file rows are retired so memory/todo links survive, then collected."""

    def _writer(self):
        neo = RecordingNeo4j()
        return StructureGraphWriter(neo), neo

    def test_delete_file_entities_retires_instead_of_deleting(self):
        writer, neo = self._writer()

        assert writer._delete_file_entities("p", ["a.py"]) is None

        assert len(neo.calls) == 2
        sym_delete, retire = neo.calls
        for q, params in neo.calls:
            assert "n.structure_path IN $paths" in q
            assert params["paths"] == ["a.py"]
        assert "DETACH DELETE sym" in sym_delete[0]
        assert "removed_file" in retire[0]
        assert "DETACH DELETE n" not in retire[0]

    def test_document_role_retires_even_with_empty_keep(self):
        writer, neo = self._writer()

        writer._delete_stale_role_entities(
            "p", "document", [], source="project-scan"
        )

        assert len(neo.calls) == 2
        for q, params in neo.calls:
            assert "n.structure_role = $role" in q
            assert "NOT (n.structure_path IN $keep)" in q
            assert "n.source = $source" in q
            assert params["role"] == "document"
            assert params["keep"] == []
            assert params["source"] == "project-scan"
        assert "removed_file" in neo.calls[1][0]

    def test_dependency_and_endpoint_still_detach_delete(self):
        for role in ("dependency", "endpoint"):
            writer, neo = self._writer()
            writer._delete_stale_role_entities("p", role, [])
            assert len(neo.calls) == 1
            q, params = neo.calls[0]
            assert "DETACH DELETE n" in q
            assert params["role"] == role

    def test_directories_retire_linked_rows_before_deleting(self):
        writer, neo = self._writer()

        writer._delete_stale_directories("p", ["src"])

        assert len(neo.calls) == 3
        for q, params in neo.calls[:2]:
            assert "n.structure_role = 'directory'" in q
            assert "ANCHORED_TO" in q and "REFERENCES_FILE" in q
            assert params["keep"] == ["src"]
        assert "removed_file" in neo.calls[1][0]
        delete_q, _ = neo.calls[2]
        assert "MATCH (d:Entity" in delete_q and "DETACH DELETE d" in delete_q

    def test_empty_keep_prunes_still_do_nothing(self):
        writer, neo = self._writer()
        assert writer._delete_stale_role_entities_multi("p", ["file"], []) == 0
        assert writer._delete_stale_directories("p", []) == 0
        assert neo.calls == []

    def _spy_collect(self, writer, neo):
        seen = []
        writer._collect_removed_files = lambda *a: seen.append((a, len(neo.calls)))
        return seen

    def test_write_project_collects_once_after_complete_scan_before_completion(self):
        writer, neo = self._writer()
        seen = self._spy_collect(writer, neo)
        scan = _make_scan()

        writer.write_project(scan, session_id="s", user_id="u")

        assert len(seen) == 1
        args, position = seen[0]
        assert args == ("test-project", None)
        completion_at = next(
            i for i, (q, _) in enumerate(neo.calls) if "RETURN count(p) AS updated" in q
        )
        assert position == completion_at

    def test_write_project_skips_collect_on_partial_scan(self):
        writer, neo = self._writer()
        seen = self._spy_collect(writer, neo)
        scan = _make_scan(files_discovered=100, files_eligible=100, files_indexed=1)
        assert scan.partial_index is True

        writer.write_project(scan, session_id="s", user_id="u")

        assert seen == []


class TestPartialIndexPruneGating:
    """#97: on a capped scan, absence from the scan map is the cap's doing.

    The incremental mtime-diff file prune and the stale-directory prune both
    key on "path absent from this scan", so both must refuse to delete while
    `partial_index` is true, like every other destructive prune.
    """

    @staticmethod
    def _writer_with_spy_prunes(stored_mtimes: dict[str, float]):
        neo4j = RecordingNeo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        # `*_` absorbs the identity argument #99 threads through every read-back and prune; these
        # spies assert WHICH paths are pruned, which that change does not touch.
        writer.get_file_mtimes = lambda project_name, *_: dict(stored_mtimes)
        calls: dict[str, list] = {"files": [], "dirs": []}
        writer._delete_file_entities = lambda project_name, rel_paths, *_: calls["files"].append(list(rel_paths))
        writer._delete_stale_directories = lambda project_name, keep, *_: calls["dirs"].append(list(keep))
        return writer, calls

    def test_partial_scan_does_not_prune_absent_files_or_directories(self):
        writer, calls = self._writer_with_spy_prunes(
            {"src/gone.py": 111.0, "src/main.py": 5.0}
        )
        scan = _make_scan(
            files=[FileEntry(rel_path="src/main.py", role="entrypoint", file_mtime=5.0)],
            directories=[DirEntry(rel_path="src")],
            files_discovered=9,
            files_eligible=9,
            files_indexed=1,
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        assert scan.partial_index is True
        # src/gone.py is stored but absent from the truncated scan map: the cap
        # dropped it, so the prune must not fire and delete it.
        assert calls["files"] == []
        assert calls["dirs"] == []

    def test_full_scan_still_prunes_absent_files_and_directories(self):
        writer, calls = self._writer_with_spy_prunes(
            {"src/gone.py": 111.0, "src/main.py": 5.0}
        )
        scan = _make_scan(
            files=[FileEntry(rel_path="src/main.py", role="entrypoint", file_mtime=5.0)],
            directories=[DirEntry(rel_path="src")],
            files_discovered=1,
            files_eligible=1,
            files_indexed=1,
        )

        writer.write_project(scan, session_id="s1", user_id="u1")

        assert scan.partial_index is False
        assert calls["files"] == [["src/gone.py"]]
        assert calls["dirs"] == [["src"]]
