"""Read-only structure graph queries.

A self-contained reader for the structural project entities and edges that
`structure_queries.StructureGraphWriter` maintains. Every Cypher statement,
parameter name and return shape here mirrors the writer module; only the
execution target differs (`self._store.execute` instead of
`self.neo4j.execute`).

Callers are expected to pass already-normalized paths (see
`menhir.domain.structure_paths.normalize_query_path`); this class performs no
path normalization of its own.
"""

from __future__ import annotations

from typing import Any


class GraphStructureReads:
    """Read helpers over the structural project graph.

    Initialized with any store exposing ``execute(query, params) -> list[dict]``.
    """

    def __init__(self, store: Any) -> None:
        self._store = store

    # ------------------------------------------------------------------
    # Coverage / indexing state
    # ------------------------------------------------------------------

    def get_project_coverage(self, project_name: str) -> dict[str, Any]:
        """Index-coverage state for a project, used to qualify negative answers.

        A structural query that finds nothing has two very different meanings: the thing
        genuinely has no dependents, or it was never indexed. Callers need this to tell them
        apart -- reporting absence as fact is how a truncated index produces a false all-clear.
        """
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'project'})
            RETURN n.files_discovered AS discovered,
                   n.files_eligible   AS eligible,
                   n.files_indexed    AS indexed,
                   n.partial_index    AS partial
            """,
            {"p": project_name},
        )
        if not rows:
            # Project absent, or scanned before coverage was recorded. Unknown, not complete.
            return {"known": False, "partial_index": False}
        r = rows[0]
        return {
            "known": r.get("indexed") is not None,
            "files_discovered": r.get("discovered"),
            "files_eligible": r.get("eligible"),
            "files_indexed": r.get("indexed"),
            "partial_index": bool(r.get("partial")),
        }

    def which_paths_indexed(self, project: str, file_paths: list[str]) -> set[str]:
        """Subset of *file_paths* that exist as indexed entities for *project*, matched EXACTLY.

        Callers pass the spellings their traversal used (normalized by
        `domain.structure_paths`). Normalizing again here, differently, is what let
        `/src/a.py` count as indexed while the traversal matched nothing (#679).
        """
        if not file_paths:
            return set()
        rows = self._store.execute(
            """
            UNWIND $paths AS p
            MATCH (n:Entity {structure_project: $proj, structure_path: p})
            RETURN DISTINCT n.structure_path AS path
            """,
            {"proj": project, "paths": list(dict.fromkeys(file_paths))},
        )
        wanted = set(file_paths)
        return {str(r["path"]) for r in rows if str(r.get("path") or "") in wanted}

    # ------------------------------------------------------------------
    # Read queries -- used by query_structure MCP tool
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
        # second caller and both are public methods -- a copy here would be a second
        # definition of the same query, free to diverge silently from the canonical one. Five
        # round trips become three; the last two are a maintainability boundary, not an
        # oversight.
        rows = self._store.execute(
            """
            CALL {
                MATCH (n:Entity {structure_project: $p})
                WITH n.structure_role AS role, count(n) AS cnt
                RETURN collect({role: role, cnt: cnt}) AS raw_entities
            }
            CALL {
                MATCH (a:Entity {structure_project: $p})-[r]->(b:Entity)
                WITH type(r) AS rel, count(r) AS cnt
                RETURN collect({rel: rel, cnt: cnt}) AS raw_edges
            }
            CALL {
                OPTIONAL MATCH (n:Entity {structure_project: $p, structure_role: 'project'})
                RETURN n.content AS description, n.stack AS stack,
                       n.indexed_description AS indexed_description
                LIMIT 1
            }
            RETURN raw_entities, raw_edges, description, stack, indexed_description
            """,
            {"p": project},
        )
        row = rows[0] if rows else {}

        def _tally(items: list[dict[str, Any]] | None, key: str) -> dict[str, int]:
            """Read the GROUPED rows back into a dict.

            The grouping happens server-side, inside each subquery, and that is load-bearing
            rather than stylistic: collecting one map per node and counting them here would
            ship a map for every entity in the project -- thousands, on a real codebase -- to
            replace a handful of aggregated rows. That would be a bandwidth regression
            introduced by a latency fix, which is worse than the finding.
            """
            counts: dict[str, int] = {}
            for item in items or []:
                name = item.get(key)
                if name is None:
                    continue
                counts[str(name)] = counts.get(str(name), 0) + int(item.get("cnt") or 0)
            return counts

        indexed_description = row.get("indexed_description")
        return {
            "project": project,
            "description": row.get("description") or "",
            # None when the project node predates the property (or is absent): the reader
            # cannot tell an empty scanner result from an unrecorded one, so it says so.
            "indexed_description": (
                None if indexed_description is None else str(indexed_description)
            ),
            "stack": row.get("stack") or "",
            "entities": _tally(row.get("raw_entities"), "role"),
            "edges": _tally(row.get("raw_edges"), "rel"),
            "coverage": self.get_project_coverage(project),
            "contains_repos": self.query_contained_repos(project),
        }

    def query_contained_repos(self, project: str) -> list[dict[str, str]]:
        """Nested repositories this project contains, via CONTAINS_REPO."""
        rows = self._store.execute(
            """
            MATCH (p:Entity {structure_project: $p, structure_role: 'project'})
                  -[r:CONTAINS_REPO]->(child:Entity {structure_role: 'project'})
            RETURN child.structure_project AS name, r.rel_path AS rel_path
            ORDER BY rel_path
            """,
            {"p": project},
        )
        return [
            {"name": str(r["name"]), "rel_path": str(r.get("rel_path") or "")}
            for r in rows
        ]

    def query_files(self, project: str, path_filter: str = "") -> list[dict[str, str]]:
        """List files in a project, optionally filtered by path prefix."""
        if path_filter:
            rows = self._store.execute(
                """
                MATCH (n:Entity {structure_project: $p})
                WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test']
                  AND n.structure_path STARTS WITH $prefix
                RETURN n.structure_path AS path, n.structure_role AS role,
                       n.content AS description,
                       coalesce(n.hot_count, 0) AS hot_count
                ORDER BY n.structure_path
                """,
                {"p": project, "prefix": path_filter},
            )
        else:
            rows = self._store.execute(
                """
                MATCH (n:Entity {structure_project: $p})
                WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test']
                RETURN n.structure_path AS path, n.structure_role AS role,
                       n.content AS description,
                       coalesce(n.hot_count, 0) AS hot_count
                ORDER BY n.structure_path
                """,
                {"p": project},
            )
        return [
            {
                "path": str(r["path"]),
                "role": str(r["role"]),
                "description": str(r.get("description", "")),
                **(
                    {"hot_count": int(r["hot_count"])}
                    if int(r.get("hot_count", 0) or 0) > 0
                    else {}
                ),
            }
            for r in rows
        ]

    def query_imports(self, project: str, file_path: str) -> dict[str, list[str]]:
        """Return what a file imports and what imports it."""
        outgoing = self._store.execute(
            """
            MATCH (a:Entity {structure_project: $p, structure_path: $f})-[:IMPORTS]->(b:Entity)
            RETURN b.structure_path AS path ORDER BY path
            """,
            {"p": project, "f": file_path},
        )
        incoming = self._store.execute(
            """
            MATCH (a:Entity)-[:IMPORTS]->(b:Entity {structure_project: $p, structure_path: $f})
            RETURN a.structure_path AS path ORDER BY path
            """,
            {"p": project, "f": file_path},
        )
        return {
            "imports": [str(r["path"]) for r in outgoing],
            "imported_by": [str(r["path"]) for r in incoming],
        }

    def query_tests(self, project: str, file_path: str = "") -> list[dict[str, str]]:
        """Return test->source mappings, optionally filtered to a source file."""
        if file_path:
            rows = self._store.execute(
                """
                MATCH (t:Entity)-[:TESTS]->(s:Entity {structure_project: $p, structure_path: $f})
                RETURN t.structure_path AS test_file, s.structure_path AS source_file
                ORDER BY t.structure_path
                """,
                {"p": project, "f": file_path},
            )
        else:
            rows = self._store.execute(
                """
                MATCH (t:Entity)-[:TESTS]->(s:Entity {structure_project: $p})
                RETURN t.structure_path AS test_file, s.structure_path AS source_file
                ORDER BY t.structure_path
                """,
                {"p": project},
            )
        return [
            {"test": str(r["test_file"]), "source": str(r["source_file"])} for r in rows
        ]

    def query_endpoints(self, project: str) -> list[dict[str, str]]:
        """Return all endpoints exposed by a project."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'endpoint'})
            RETURN n.name AS name, n.content AS description, n.structure_path AS path
            ORDER BY n.name
            """,
            {"p": project},
        )
        return [
            {
                "name": str(r["name"]),
                "description": str(r.get("description", "")),
                "path": str(r.get("path", "")),
            }
            for r in rows
        ]

    def query_context(self, project: str, path: str) -> dict[str, Any]:
        """Return full context for a single file: summary, symbols, imports, imported_by, tested_by."""
        if not path:
            raise ValueError("path is required for context query")

        # CF-73: one round trip, not five. The five statements this replaces all anchored on
        # the same `(f:Entity {structure_project, structure_path})` pattern and were independent
        # of one another, so they compose as OPTIONAL MATCH branches over one anchor.
        #
        # Each branch is collected in its OWN `CALL { ... }` subquery, which is the part that
        # matters. Chaining OPTIONAL MATCHes in a single scope multiplies rows -- two symbols
        # times two importers is four rows -- and the counts then come out wrong in a way that
        # only shows on a file that has several of both. A per-branch subquery aggregates before
        # the next branch runs, so each returns exactly one list.
        #
        # `[x IN collect(...) WHERE x IS NOT NULL]` is not defensive noise: OPTIONAL MATCH on a
        # file with no symbols yields one row of nulls, so an unfiltered collect returns `[null]`
        # rather than `[]`, and a null path would reach the MCP caller as the string "None".
        #
        # The importer and tester branches are deliberately NOT filtered by `structure_project`,
        # because the originals were not either -- `MATCH (importer:Entity)` qualified only the
        # anchor. That is a cross-project leak (filed CF-224) but fixing it here would change
        # what this returns under cover of a performance change. Pinned by
        # `test_context_does_not_cross_project_boundaries`.
        rows = self._store.execute(
            """
            MATCH (f:Entity {structure_project: $p, structure_path: $path})
            CALL {
                WITH f
                OPTIONAL MATCH (f)-[:DEFINES]->(sym:Entity)
                WHERE sym.structure_role = 'symbol' AND sym.structure_project = $p
                WITH sym ORDER BY sym.symbol_line
                RETURN collect(CASE WHEN sym IS NULL THEN null ELSE {
                    name: sym.name, kind: sym.symbol_kind, sig: sym.symbol_signature,
                    doc: sym.content, line: sym.symbol_line, parent: sym.symbol_parent,
                    decorator: sym.symbol_decorator
                } END) AS raw_symbols
            }
            CALL {
                WITH f
                OPTIONAL MATCH (f)-[:IMPORTS]->(imp:Entity {structure_project: $p})
                WITH imp ORDER BY imp.structure_path
                RETURN collect(imp.structure_path) AS raw_imports
            }
            CALL {
                WITH f
            // CF-224: every branch carries `structure_project`, not only the anchor. An
            // unqualified `MATCH (importer:Entity)` returns importers from EVERY project in the
            // database -- and because two projects routinely share file paths, the leaked value
            // looks exactly like one of the caller's own files.
                OPTIONAL MATCH (importer:Entity {structure_project: $p})-[:IMPORTS]->(f)
                WITH importer ORDER BY importer.structure_path
                RETURN collect(importer.structure_path) AS raw_imported_by
            }
            CALL {
                WITH f
                OPTIONAL MATCH (t:Entity {structure_project: $p})-[:TESTS]->(f)
                WITH t ORDER BY t.structure_path
                RETURN collect(t.structure_path) AS raw_tested_by
            }
            RETURN f.content AS summary,
                   coalesce(f.symbols_truncated, false) AS truncated,
                   [x IN raw_symbols WHERE x IS NOT NULL] AS symbols,
                   [x IN raw_imports WHERE x IS NOT NULL] AS imports,
                   [x IN raw_imported_by WHERE x IS NOT NULL] AS imported_by,
                   [x IN raw_tested_by WHERE x IS NOT NULL] AS tested_by
            """,
            {"p": project, "path": path},
        )
        if not rows:
            return {"error": f"File not found in structure graph: {path}"}

        row = rows[0]
        symbols = [
            {
                "name": str(r.get("name") or ""),
                "kind": str(r.get("kind") or ""),
                "sig": str(r.get("sig") or ""),
                "doc": str(r.get("doc") or ""),
                "line": int(r["line"]) if r.get("line") is not None else 0,
                "parent": str(r.get("parent") or ""),
                "decorator": str(r.get("decorator") or ""),
            }
            for r in (row.get("symbols") or [])
        ]
        return {
            "path": path,
            "summary": str(row.get("summary", "")),
            "truncated": bool(row.get("truncated", False)),
            "symbols": symbols,
            "imports": [str(x) for x in (row.get("imports") or [])],
            "imported_by": [str(x) for x in (row.get("imported_by") or [])],
            "tested_by": [str(x) for x in (row.get("tested_by") or [])],
        }
