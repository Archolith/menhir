"""Read queries behind the query_structure MCP tool.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.structure_queries_core import (
    _command_for,
    _runner_by_extension,
    _set_properties,
    _suite_command,
)


class StructureReadMixin:
    """Read queries behind the query_structure MCP tool."""

    # ------------------------------------------------------------------
    # Read queries — used by query_structure MCP tool
    # ------------------------------------------------------------------

    def query_overview(self, project: str) -> dict[str, Any]:
        """Return a project summary with entity/edge counts by type."""
        # CF-73: the three independent reads become one. Each is a separate `CALL { ... }` so
        # the two aggregations cannot multiply each other's rows, and none imports a variable,
        # so there is no anchor whose absence would collapse the result.
        #
        # That last point is the trap worth naming: anchoring this on the project node would
        # turn an unknown project from "empty aggregates" into NO ROWS, and the method would
        # start raising or returning nothing where it used to return zeros. The description
        # branch is therefore OPTIONAL MATCH, and it is the only branch that touches the project
        # node at all. Pinned by `test_overview_of_an_unknown_project_is_empty_rather_than_an_error`.
        #
        # `get_project_coverage` and `query_contained_repos` stay as their own round trips.
        # Inlining their Cypher would take this to one call, but `get_project_coverage` has a
        # second caller (:1096) and both are public methods -- a copy here would be a second
        # definition of the same query, free to diverge silently from the canonical one. Five
        # round trips become three; the last two are a maintainability boundary, not an
        # oversight.
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_overview(project)

    def query_contained_repos(self, project: str) -> list[dict[str, str]]:
        """Nested repositories this project contains, via CONTAINS_REPO."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_contained_repos(project)

    def query_files(self, project: str, path_filter: str = "") -> list[dict[str, str]]:
        """List files in a project, optionally filtered by path prefix."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if path_filter:
            path_filter = self._query_path(project, path_filter, prefix=True)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_files(project, path_filter)

    def query_documents(
        self, project: str, path_filter: str = "", document_type: str | None = None
    ) -> list[dict[str, str]]:
        """List document entities ingested via ingest_document for a project.

        Args:
            project: Project name.
            path_filter: Optional path prefix filter.
            document_type: Optional document_type filter (generic, wiki_article, reference_article).
        """
        params: dict[str, Any] = {"p": project}
        conditions: list[str] = []

        if path_filter:
            conditions.append("n.structure_path STARTS WITH $prefix")
            params["prefix"] = path_filter

        if document_type:
            conditions.append("n.document_type = $doc_type")
            params["doc_type"] = document_type

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{structure_project: $p, structure_role: 'document'}})
            WHERE {where_clause}
            RETURN n.name AS name, n.structure_path AS path,
                   n.content AS description, n.root_path AS root_path,
                   n.document_type AS doc_type, n.source AS source
            ORDER BY n.name
            """,
            params,
        )
        return [
            {
                "name": str(r["name"]),
                "path": str(r["path"]),
                **_set_properties(r, ("description", "root_path", "doc_type", "source")),
            }
            for r in rows
        ]

    def query_imports(self, project: str, file_path: str) -> dict[str, list[str]]:
        """Return what a file imports and what imports it."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        file_path = self._query_path(project, file_path)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_imports(project, file_path)

    def query_tests(self, project: str, file_path: str = "") -> list[dict[str, str]]:
        """Return test→source mappings, optionally filtered to a source file."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if file_path:
            file_path = self._query_path(project, file_path)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_tests(project, file_path)

    def query_endpoints(self, project: str) -> list[dict[str, str]]:
        """Return all endpoints exposed by a project."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_endpoints(project)

    def query_dependencies(self, project: str) -> list[str]:
        """Return external dependency names for a project."""
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'dependency'})
            RETURN n.name AS name ORDER BY name
            """,
            {"p": project},
        )
        return [str(r["name"]) for r in rows]

    def query_cross_refs(self, project: str) -> list[dict[str, str]]:
        """Return cross-project CALLS edges from a project."""
        rows = self.neo4j.execute(
            """
            MATCH (a:Entity {structure_project: $p, structure_role: 'project'})-[r:CALLS]->(b:Entity)
            RETURN b.name AS target, r.mechanism AS mechanism, r.evidence AS evidence
            ORDER BY b.name
            """,
            {"p": project},
        )
        return [
            {
                "target": str(r["target"]),
                "mechanism": str(r.get("mechanism", "")),
                "evidence": str(r.get("evidence", "")),
            }
            for r in rows
        ]

    def query_blast_radius(
        self,
        project: str,
        file_paths: list[str],
        max_depth: int = 5,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Trace transitive reverse-imports from changed files + map to affected tests.

        Returns {
            "changed": [...],
            "directly_affected": [...],
            "transitively_affected": [...],
            "affected_tests": [...],
            "cross_project_refs": [...],
        }
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        # #679: every sub-query below matches the stored spelling. Normalizing here, once,
        # keeps changed_set, all_impacted, the caller query and the coverage check in step.
        file_paths = self._query_paths(project, list(file_paths))
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_blast_radius(
            project, file_paths, max_depth=max_depth, namespace=namespace
        )

    def query_affected_tests(
        self, project: str, file_paths: list[str] | None = None, max_depth: int = 5
    ) -> dict[str, Any]:
        """Given changed files (or auto-detect from git), return the minimal test set.

        Returns {
            "changed_files": [...],
            "test_files": [...],
            "test_command": "pytest ...",
        }
        """
        if not file_paths:
            # Nothing named: the whole project's suites, one per stack root the scan found.
            suites = self._suite_commands(self._project_stamps(project))
            return {
                "changed_files": [],
                "test_files": [],
                "test_command": "\n".join(suites) if suites else "pytest",
                "test_commands": suites,
            }

        # Get the full blast radius first
        radius = self.query_blast_radius(project, file_paths, max_depth=max_depth)
        file_paths = radius["changed"]  # the stored spellings it actually matched (#679)

        # Collect unique test files
        test_files = sorted({t["test"] for t in radius["affected_tests"]})

        # #681: one command per (stack root, runner), run from that root.
        test_commands = self._test_commands(project, test_files)
        if test_commands:
            test_cmd = "\n".join(test_commands)
        else:
            # No tests selected: the suites of the stacks the changed files belong to.
            stamps = self._stamps(project, file_paths)
            suites = self._suite_commands(set(stamps.values()))
            test_commands = []
            test_cmd = "\n".join(
                f"{cmd}  # no specific tests found — run full suite" for cmd in suites
            ) or "pytest  # no specific tests found — run full suite"

        return {
            "changed_files": file_paths,
            # Nearest first, as the traversal returned them: the formatter shows only the start.
            "affected_source_files": list(dict.fromkeys(
                [*sorted(radius["directly_affected"]), *radius["transitively_affected"]]
            )),
            "test_files": test_files,
            "test_command": test_cmd,
            "test_commands": test_commands,
            # Carried through from the blast-radius traversal: an empty test set is only
            # meaningful when the inputs were indexed and the project index is complete.
            "unindexed_paths": radius.get("unindexed_paths", []),
            "coverage": radius.get("coverage", {}),
            "max_depth": max_depth,
            "depth_truncated": radius.get("depth_truncated", False),
        }

    def _stamps(self, project: str, paths: list[str]) -> dict[str, tuple[str, str]]:
        """(stack root, runner) the scan stamped on each of *paths*; unstamped paths are absent."""
        if not paths:
            return {}
        rows = self.neo4j.execute(
            """
            UNWIND $paths AS tp
            MATCH (t:Entity {structure_project: $p, structure_path: tp})
            RETURN t.structure_path AS path,
                   t.structure_stack_root AS stack_root,
                   t.structure_test_runner AS runner
            """,
            {"p": project, "paths": sorted(set(paths))},
        )
        return {
            str(r["path"]): (str(r.get("stack_root") or "."), str(r["runner"]))
            for r in rows
            if r.get("path") and r.get("runner")
        }

    def _project_stamps(self, project: str) -> set[tuple[str, str]]:
        rows = self.neo4j.execute(
            """
            MATCH (t:Entity {structure_project: $p})
            WHERE coalesce(t.structure_test_runner, '') <> ''
            RETURN DISTINCT t.structure_stack_root AS stack_root,
                   t.structure_test_runner AS runner
            """,
            {"p": project},
        )
        return {(str(r.get("stack_root") or "."), str(r["runner"])) for r in rows if r.get("runner")}

    @staticmethod
    def _suite_commands(pairs: set[tuple[str, str]]) -> list[str]:
        return [_suite_command(root, runner) for root, runner in sorted(pairs)]

    def _test_commands(self, project: str, test_files: list[str]) -> list[str]:
        """Commands that run *test_files*, grouped by the stack root and runner the scan stamped.

        A directory selection (from a `conftest.py`) carries no stamp of its own; it takes the
        stamp of the conftest that selected it, so it runs from the same root as its siblings.
        """
        if not test_files:
            return []
        source = {t: (f"{t}conftest.py" if t != "./" else "conftest.py") if t.endswith("/") else t
                  for t in test_files}
        stamped = self._stamps(project, list(source.values()))
        groups: dict[tuple[str, str], list[str]] = {}
        for test in test_files:
            root, runner = stamped.get(source[test]) or (".", _runner_by_extension(test))
            if not runner:
                continue
            groups.setdefault((root, runner), []).append(test)
        return [_command_for(root, runner, tests) for (root, runner), tests in sorted(groups.items())]

    def resolve_structural_neighbors(self, project: str, file_path: str) -> list[str]:
        """Return the file's UUID plus UUIDs of its imports, importers, and testers."""
        result = self.resolve_structural_neighbors_bulk([project], file_path)
        return result[1] if result else []

    def resolve_structural_neighbors_bulk(
        self, projects: list[str], file_path: str
    ) -> tuple[str, list[str]] | None:
        """Return neighbors only if the reference identifies one file across the supplied projects."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        matches = (self._backend or build_graph_backend(self.neo4j)).resolve_structural_entities(
            projects, [file_path], limit=None
        )
        if len(matches) != 1:
            return None
        file = matches[0]
        rows = self.neo4j.execute(
            """
            MATCH (f:Entity {uuid: $uuid, structure_project: $project, structure_path: $path})
            // CF-224: neighbors supply recall candidates, so every branch stays in the project.
            OPTIONAL MATCH (f)-[:IMPORTS]->(imp:Entity {structure_project: $project})
            WHERE imp.structure_project_id = f.structure_project_id
               OR (imp.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            OPTIONAL MATCH (importer:Entity {structure_project: $project})-[:IMPORTS]->(f)
            WHERE importer.structure_project_id = f.structure_project_id
               OR (importer.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            OPTIONAL MATCH (tester:Entity {structure_project: $project})-[:TESTS]->(f)
            WHERE tester.structure_project_id = f.structure_project_id
               OR (tester.structure_project_id IS NULL AND f.structure_project_id IS NULL)
            RETURN f.uuid AS file_uuid,
                   collect(DISTINCT imp.uuid) AS import_uuids,
                   collect(DISTINCT importer.uuid) AS importer_uuids,
                   collect(DISTINCT tester.uuid) AS tester_uuids
            """,
            file,
        )
        if not rows:
            return None
        row = rows[0]
        file_uuid = row.get("file_uuid")
        if not file_uuid:
            return None

        uuids: set[str] = {str(file_uuid)}
        for key in ("import_uuids", "importer_uuids", "tester_uuids"):
            for uuid in row.get(key) or []:
                if uuid:
                    uuids.add(str(uuid))
        return file["project"], sorted(uuids)

    def query_linked_memories(
        self,
        project: str,
        file_paths: list[str],
        limit: int = 10,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, str]]:
        """Find semantic memories anchored to the given structural file paths.

        The result is restricted to the given namespace when one is supplied, and
        unfiltered when it is None.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_linked_memories(
            project, file_paths, limit=limit, namespace=namespace
        )

    def list_projects(self) -> list[dict[str, str]]:
        """Return all ingested project entities."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_structure_projects()

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_orphan_structure_projects()

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a file (exact path), directory prefix (trailing /), or whole project."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if path:
            path = self._query_path(project, path, prefix=True)
        return (self._backend or build_graph_backend(self.neo4j)).query_symbols(project, path)

    def query_context(self, project: str, path: str = "") -> dict[str, Any]:
        """Return full context for a single file: summary, symbols, imports, imported_by, tested_by."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        if not path:
            raise ValueError("path is required for context query")
        path = self._query_path(project, path)
        return (self._backend or build_graph_backend(self.neo4j)).structure_reads().query_context(project, path)
