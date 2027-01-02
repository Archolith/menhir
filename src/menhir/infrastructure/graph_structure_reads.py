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

from collections.abc import Iterable
from typing import Any

from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.structure_queries_retire import REMOVED_FILE_ROLE
from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher, tenant_scope_params, namespace_to_group_ids
from menhir.domain.structure_paths import INDEXED_FILE_ROLES

#: How often an answer made of several queries is asked again while a save changes the graph.
_CONSISTENT_READ_TRIES = 3


@graph_operations("structure_reads")
class GraphStructureReads:
    """Read helpers over the structural project graph.

    Initialized with any store exposing ``execute(query, params) -> list[dict]``.
    """

    def __init__(self, store: Any, *, group_importers: bool = False) -> None:
        self._store = store
        self._group_importers = group_importers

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
                   n.partial_index    AS partial,
                   n.files_symbols_truncated AS without_symbols,
                   n.function_folders AS function_folders,
                   n.filled_folders   AS filled_folders,
                   n.folders_without_functions AS folders_without_functions,
                   n.fill_stopped     AS fill_stopped,
                   n.files_unfollowed_imports AS unfollowed_imports,
                   n.folders_total    AS folders_total,
                   n.folders_pending  AS folders_pending,
                   n.scanner_schema   AS scanner_schema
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
            "files_symbols_truncated": int(r.get("without_symbols") or 0),
            "function_folders": [str(folder) for folder in r.get("function_folders") or []],
            # What the background fill (services/structure_fill.py) did, has left and stopped for.
            "filled_folders": [str(folder) for folder in r.get("filled_folders") or []],
            "folders_without_functions": r.get("folders_without_functions"),
            "fill_stopped": str(r.get("fill_stopped") or ""),
            "files_unfollowed_imports": int(r.get("unfollowed_imports") or 0),
            # A save by folder that is under way, or was cut short (`structure_publication`).
            "folders_total": int(r.get("folders_total") or 0),
            "folders_pending": int(r.get("folders_pending") or 0),
            "first_scan": bool(r.get("folders_pending")) and r.get("scanner_schema") is None,
        }

    def _revision(self, project: str) -> tuple[Any, Any]:
        """Changes with every transaction that saves scanned structure for *project*."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'project'})
            RETURN n.structure_revision AS revision, n.scan_fingerprint AS fingerprint
            """,
            {"p": project},
        )
        return (rows[0].get("revision"), rows[0].get("fingerprint")) if rows else (None, None)

    def which_paths_indexed(self, project: str, file_paths: list[str]) -> set[str]:
        """Subset of *file_paths* that exist as indexed files for *project*, matched EXACTLY.

        Only a node whose ``structure_role`` is in ``INDEXED_FILE_ROLES`` counts as a file: a
        directory, symbol, endpoint, project node, retired row (``removed_file``, #910) or a
        node with no role is not one. Callers pass the spellings their traversal used
        (normalized by `domain.structure_paths`). Normalizing again here, differently, is what
        let `/src/a.py` count as indexed while the traversal matched nothing (#679).
        """
        if not file_paths:
            return set()
        role_list = ", ".join(f"'{role}'" for role in sorted(INDEXED_FILE_ROLES))
        rows = self._store.execute(
            f"""
            UNWIND $paths AS p
            MATCH (n:Entity {{structure_project: $proj, structure_path: p}})
            WHERE coalesce(n.structure_role, '') <> '{REMOVED_FILE_ROLE}'
              AND n.structure_role IN [{role_list}]
            RETURN DISTINCT n.structure_path AS path
            """,
            {"proj": project, "paths": list(dict.fromkeys(file_paths))},
        )
        wanted = set(file_paths)
        return {str(r["path"]) for r in rows if str(r.get("path") or "") in wanted}

    def _non_file_paths(self, project: str, paths: list[str]) -> dict[str, str]:
        """Roles of the requested *paths* that exist but are not indexed files.

        A retired row (``removed_file``) and a row with no role are left out; these paths stay
        in the caller's ``unindexed_paths`` so every refusal still fires.
        """
        if not paths:
            return {}
        rows = self._store.execute(
            f"""
            UNWIND $paths AS p
            MATCH (n:Entity {{structure_project: $proj, structure_path: p}})
            WHERE n.structure_role IS NOT NULL
              AND NOT n.structure_role IN $roles
              AND n.structure_role <> '{REMOVED_FILE_ROLE}'
            RETURN DISTINCT n.structure_path AS path, n.structure_role AS role
            """,
            {
                "proj": project,
                "paths": list(dict.fromkeys(paths)),
                "roles": sorted(INDEXED_FILE_ROLES),
            },
        )
        wanted = set(paths)
        return {
            str(r["path"]): str(r["role"])
            for r in rows
            if r.get("path") and r.get("role") is not None
            and str(r["path"]) in wanted
        }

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
            f"""
            CALL {{
                MATCH (n:Entity {{structure_project: $p}})
                WHERE coalesce(n.structure_role, '') <> '{REMOVED_FILE_ROLE}'
                WITH n.structure_role AS role, count(n) AS cnt
                RETURN collect({{role: role, cnt: cnt}}) AS raw_entities
            }}
            CALL {{
                MATCH (a:Entity {{structure_project: $p}})-[r]->(b:Entity)
                WITH type(r) AS rel, count(r) AS cnt
                RETURN collect({{rel: rel, cnt: cnt}}) AS raw_edges
            }}
            CALL {{
                OPTIONAL MATCH (n:Entity {{structure_project: $p, structure_role: 'project'}})
                RETURN n.content AS description, n.stack AS stack,
                       n.indexed_description AS indexed_description
                LIMIT 1
            }}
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

    # Evidence reads are keyed by ``structure_project_id``, never by display name: two checkouts
    # or forks can share a name, and evidence for one must not carry the other's content.
    # An ``ingest_document`` node (``source = 'document-ingest'``) is written outside any scan,
    # so it is excluded from the entity tally (the Cypher is shared by Neo4j and FalkorDB).
    # A retired row (``removed_file``, #910) keeps a memory link for a file that is gone, so the
    # tally leaves it out too; a row with no ``structure_role`` still counts.

    def query_evidence_overview(self, project_id: str) -> dict[str, Any]:
        """Summary of the project with this id: entity/edge counts, stack, indexed description."""
        rows = self._store.execute(
            f"""
            CALL {{
                MATCH (n:Entity {{structure_project_id: $pid}})
                WHERE NOT (n.structure_role = 'document' AND coalesce(n.source, '') = 'document-ingest')
                  AND coalesce(n.structure_role, '') <> '{REMOVED_FILE_ROLE}'
                WITH n.structure_role AS role, count(n) AS cnt
                RETURN collect({{role: role, cnt: cnt}}) AS raw_entities
            }}
            CALL {{
                MATCH (a:Entity {{structure_project_id: $pid}})-[r]->(b:Entity)
                WITH type(r) AS rel, count(r) AS cnt
                RETURN collect({{rel: rel, cnt: cnt}}) AS raw_edges
            }}
            CALL {{
                OPTIONAL MATCH (n:Entity {{structure_project_id: $pid, structure_role: 'project'}})
                RETURN n.content AS description, n.stack AS stack,
                       n.indexed_description AS indexed_description
                LIMIT 1
            }}
            RETURN raw_entities, raw_edges, description, stack, indexed_description
            """,
            {"pid": project_id},
        )
        row = rows[0] if rows else {}

        def _tally(items: list[dict[str, Any]] | None, key: str) -> dict[str, int]:
            counts: dict[str, int] = {}
            for item in items or []:
                name = item.get(key)
                if name is None:
                    continue
                counts[str(name)] = counts.get(str(name), 0) + int(item.get("cnt") or 0)
            return counts

        indexed_description = row.get("indexed_description")
        return {
            "project_id": project_id,
            "description": row.get("description") or "",
            "indexed_description": (
                None if indexed_description is None else str(indexed_description)
            ),
            "stack": row.get("stack") or "",
            "entities": _tally(row.get("raw_entities"), "role"),
            "edges": _tally(row.get("raw_edges"), "rel"),
        }

    def query_evidence_files(self, project_id: str) -> list[dict[str, str]]:
        """File entities of the project with this id."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project_id: $pid})
            WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test']
            RETURN n.structure_path AS path, n.structure_role AS role,
                   n.content AS description
            ORDER BY n.structure_path
            """,
            {"pid": project_id},
        )
        return [
            {
                "path": str(r["path"]),
                "role": str(r["role"]),
                "description": str(r.get("description") or ""),
            }
            for r in rows
        ]

    def query_evidence_documents(self, project_id: str) -> list[dict[str, str]]:
        """Document entities of the project with this id (``source`` kept so callers can filter)."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project_id: $pid, structure_role: 'document'})
            RETURN n.name AS name, n.structure_path AS path,
                   n.document_type AS doc_type, n.source AS source
            ORDER BY n.name
            """,
            {"pid": project_id},
        )
        return [
            {
                "name": str(r.get("name") or ""),
                "path": str(r.get("path") or ""),
                "doc_type": r.get("doc_type"),
                "source": str(r.get("source") or ""),
            }
            for r in rows
        ]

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
                WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test', 'document']
                  AND NOT (n.structure_role = 'document' AND coalesce(n.source, '') = 'document-ingest')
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
                WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test', 'document']
                  AND NOT (n.structure_role = 'document' AND coalesce(n.source, '') = 'document-ingest')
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
            MATCH (a:Entity {structure_project: $p, structure_path: $f})-[:IMPORTS]->(b:Entity {structure_project: $p})
            RETURN b.structure_path AS path ORDER BY path
            """,
            {"p": project, "f": file_path},
        )
        incoming = self._store.execute(
            """
            MATCH (a:Entity {structure_project: $p})-[:IMPORTS]->(b:Entity {structure_project: $p, structure_path: $f})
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
                MATCH (t:Entity {structure_project: $p})-[:TESTS]->(s:Entity {structure_project: $p, structure_path: $f})
                RETURN t.structure_path AS test_file, s.structure_path AS source_file
                ORDER BY t.structure_path
                """,
                {"p": project, "f": file_path},
            )
        else:
            rows = self._store.execute(
                """
                MATCH (t:Entity {structure_project: $p})-[:TESTS]->(s:Entity {structure_project: $p})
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
            ORDER BY n.name, n.structure_path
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
        # Only a row whose role is an indexed file role is a file (INDEXED_FILE_ROLES): a
        # directory, symbol, endpoint or project node answers "File not found", not an empty
        # context. Built by .replace so the Cypher braces below stay unescaped.
        role_list = ", ".join(f"'{role}'" for role in sorted(INDEXED_FILE_ROLES))
        rows = self._store.execute(
            """
            MATCH (f:Entity {structure_project: $p, structure_path: $path})
            WHERE coalesce(f.structure_role, '') <> 'removed_file'
              AND f.structure_role IN [FILE_ROLES]
            CALL {
                WITH f
                OPTIONAL MATCH (f)-[:DEFINES]->(sym:Entity)
                WHERE sym.structure_role = 'symbol' AND sym.structure_project = $p
                WITH sym ORDER BY sym.symbol_line, sym.name, sym.structure_path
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
            """.replace("FILE_ROLES", role_list),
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
        if not file_paths:
            return []
        # Isolation is opt-in (domain/namespace.py): an unspecified namespace must not filter,
        # so the predicate is omitted entirely rather than passed as a null-guarded no-op.
        # Predicated on group_id, the load-bearing isolation boundary -- `namespace` on a node
        # is only the defense-in-depth stamp. NULL group_id therefore does NOT match a scoped
        # read: this is a leak fix, so an unstamped node fails closed rather than open.
        params = {"p": project, "paths": file_paths, "limit": limit}
        tenancy_filter = ""
        if namespace is not None:
            tenancy_filter = "AND " + tenant_scope_cypher("sem", scheme=TenancyScheme.GRAPHITI_GROUP)
            params["tenant_namespaces"] = namespace_to_group_ids(namespace)
        rows = self._store.execute(
            f"""
            UNWIND $paths AS fp
            MATCH (struct:Entity {{structure_project: $p, structure_path: fp}})
                  <-[r:ANCHORED_TO]-(sem:Entity)
            WHERE sem.structure_role IS NULL
              AND coalesce(sem.freshness, 'ACTIVE') <> 'GONE'
              {tenancy_filter}
            {row_erasure_gate_cypher("sem", "sem, struct, r")}
            WITH sem, struct, r
            ORDER BY sem.last_accessed DESC
            RETURN sem.uuid AS uuid,
                   sem.name AS name,
                   left(coalesce(sem.content, sem.summary, ''), 120) AS preview,
                   collect(DISTINCT struct.structure_path)[0] AS linked_file,
                   collect(DISTINCT r.anchor_source)[0] AS anchor_source,
                   max(sem.last_accessed) AS last_accessed
            ORDER BY last_accessed DESC
            LIMIT $limit
            """,
            params,
        )
        return [
            {
                "uuid": str(r["uuid"]),
                "name": str(r.get("name", "")),
                "preview": str(r.get("preview", "")),
                "linked_file": str(r.get("linked_file", "")),
                "anchor_source": str(r.get("anchor_source", "")),
            }
            for r in rows
            if r.get("uuid")
        ]

    def _uncertain_callers(self, project: str, file_paths: list[str]) -> list[dict[str, Any]] | None:
        """Python functions in *file_paths* whose callers the links do not show, or may not all show.

        ``uses`` is how often the name is used in code no link accounts for: every use when the function
        has no caller, else the calls whose target was not certain and the uses that are not calls. Zero
        means nothing uses the name. None for a project indexed before the names were counted.
        """
        rows = self._store.execute(
            """
            UNWIND $paths AS changed_path
            // One MATCH: FalkorDB 6 loses rows when a one-node MATCH after UNWIND is followed by a
            // second MATCH that travels from that node.
            MATCH (f:Entity {structure_project: $p, structure_path: changed_path})
                  -[:DEFINES]->(s:Entity {structure_role: 'symbol'})
            WHERE changed_path ENDS WITH '.py' AND f.structure_role <> 'test'
              AND s.symbol_kind <> 'class' AND NOT (s.name STARTS WITH '__' AND s.name ENDS WITH '__')
            OPTIONAL MATCH (s)<-[:CALLS]-(caller:Entity {structure_role: 'symbol', structure_project: $p})
            RETURN changed_path AS path, s.name AS name, s.symbol_parent AS parent, count(caller) AS callers
            ORDER BY path, parent, name
            """,
            {"p": project, "paths": file_paths},
        )
        if not rows:
            return []
        stored = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $p, structure_role: 'project'})
            WHERE n.name_uses IS NOT NULL
            RETURN [row IN n.name_uses WHERE split(row, ' ')[0] IN $names] AS name_uses,
                   n.name_uses_partial AS partial
            """,
            {"p": project, "names": sorted({str(r["name"]) for r in rows})},
        )
        if not stored:
            return None
        counts = {name: (int(uses), int(calls)) for name, uses, calls in (row.split(" ") for row in stored[0]["name_uses"])}
        found = []
        for r in rows:
            uses, unmatched = counts.get(str(r["name"]), (0, 0))
            has_caller = int(r["callers"]) > 0
            if not (unmatched if has_caller else uses or not stored[0]["partial"]):
                continue
            found.append({
                "function": f"{r['parent']}.{r['name']}" if r.get("parent") else str(r["name"]),
                "file": str(r["path"]),
                "has_caller": has_caller,
                "uses": unmatched if has_caller else uses,
            })
        return found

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
            "cross_project_dependents": [...],
        }

        The answer takes several queries, so it is asked again when a save moved the graph under
        it. After ``_CONSISTENT_READ_TRIES`` the last answer stands: ``coverage`` says that a save
        is under way.

        `cross_project_refs` are projects this one calls; `cross_project_dependents` are the
        projects that call this one, so only those are impacted by the change (#913).
        """
        for _ in range(_CONSISTENT_READ_TRIES):
            before = self._revision(project)
            answer = self._blast_radius(project, file_paths, max_depth, namespace=namespace)
            if self._revision(project) == before:
                break
        return answer

    def _import_rows(
        self, project: str, paths: list[str], hop: int, visited: set[str], test_visited: set[str],
        tracing_tests: bool,
    ) -> Iterable[dict[str, Any]]:
        # The first hop must also return changed tests with no importers.
        # Small frontiers rarely repay sending the visited set over Bolt.
        if self._group_importers and hop > 1 and len(paths) >= 64:
            # A test reached via production code may still be new to the
            # test-only traversal. Prune only nodes exhausted by both walks.
            seen = visited & test_visited if tracing_tests else visited
            groups = self._store.execute(
                """
                UNWIND $layer AS lp
                MATCH (t:Entity {structure_project: $p, structure_path: lp})
                      <-[:IMPORTS]-(i:Entity {structure_project: $p})
                WHERE NOT i.structure_path IN $seen
                RETURN lp AS target, i.structure_role AS importer_role,
                       collect(i.structure_path) AS importers
                """,
                {"p": project, "layer": paths, "seen": sorted(seen)},
            )
            for group in groups:
                for path in group["importers"]:
                    yield {"target": group["target"], "importer_role": group["importer_role"], "importer_path": path}
            return
        yield from self._store.execute(
            """
            UNWIND $layer AS lp
            MATCH (t:Entity {structure_project: $p, structure_path: lp})
            OPTIONAL MATCH (t)<-[:IMPORTS]-(i:Entity {structure_project: $p})
            RETURN lp AS target, t.structure_role AS target_role,
                   i.structure_path AS importer_path, i.structure_role AS importer_role
            """,
            {"p": project, "layer": paths},
        )

    def _blast_radius(
        self, project: str, file_paths: list[str], max_depth: int, namespace: str | None
    ) -> dict[str, Any]:
        # Imported lazily: structure_queries is the writer this reader mirrors, and a
        # module-level import would be circular. Reading the caps and _test_selection off the
        # module (rather than copying the values) keeps any test monkeypatching of them in
        # force for this reader too.
        from menhir.infrastructure import structure_queries as _sq
        from menhir.domain.todo_location import (
            DEFAULT_TODO_NAMESPACE as _DEFAULT_TODO_NAMESPACE,
        )

        # Callers pass already-normalized spellings (see domain.structure_paths); this reader
        # performs no normalization of its own, so the traversal, the caller query and the
        # coverage check all stay in step with what was asked for (#679).
        file_paths = list(file_paths)

        # Reverse-import BFS, one single-hop query per level. A variable-length path match
        # enumerates every path, and the import graph has cycles (package `__init__` edges):
        # one call ran 16+ minutes on menhir's own graph. Each node is expanded at most once.
        changed_set = set(file_paths)
        min_hop: dict[str, int] = {}
        # #681: a test that imports changed code is affected whatever its name says. Only a
        # test that imports it directly, or through test helpers alone, is selected: reaching
        # `tests/conftest.py` through five source hops would select the whole suite for over a
        # third of the files in a real project, which is "run everything" with extra steps.
        # value: (hop, changed file it reaches through a chain of tests only)
        importing_tests: dict[str, tuple[int, str]] = {}
        # layer: path -> changed file it was first reached from (smallest at that hop)
        layer: dict[str, str] = {p: p for p in file_paths}
        test_layer: dict[str, str] = dict(layer)  # nodes reached through tests only
        visited = set(changed_set)
        test_visited = set(changed_set)
        for hop in range(1, max_depth + 1):
            if not layer and not test_layer:
                break
            rows = self._import_rows(
                project, sorted(layer.keys() | test_layer.keys()), hop, visited, test_visited, bool(test_layer),
            )
            next_layer: dict[str, str] = {}
            next_test: dict[str, str] = {}
            for row in rows:
                target = row.get("target")
                if hop == 1 and target in changed_set and row.get("target_role") == "test":
                    importing_tests[target] = (0, target)
                imp = row.get("importer_path")
                if not imp or imp in changed_set:
                    continue
                if target in layer and imp not in visited:
                    origin = layer[target]
                    next_layer[imp] = min(origin, next_layer.get(imp, origin))
                if target in test_layer and imp not in test_visited and row.get("importer_role") == "test":
                    origin = test_layer[target]
                    next_test[imp] = min(origin, next_test.get(imp, origin))
            for imp in next_layer:
                min_hop[imp] = hop
            for imp, origin in next_test.items():
                importing_tests.setdefault(imp, (hop, origin))
            visited |= next_layer.keys()
            test_visited |= next_test.keys()
            layer, test_layer = next_layer, next_test

        direct = {p for p, hop in min_hop.items() if hop == 1}
        transitive = set(min_hop) - direct

        # #683: say when max_depth cut the traversal. Only files first reached AT the limit can
        # have importers beyond it; one single-hop look from them is enough.
        frontier = sorted(p for p, hop in min_hop.items() if hop >= max_depth)
        depth_truncated = False
        if frontier:
            beyond = self._store.execute(
                """
                UNWIND $frontier AS fp
                MATCH (f:Entity {structure_project: $p, structure_path: fp})
                      <-[:IMPORTS]-(nxt:Entity {structure_project: $p})
                WHERE NOT (nxt.structure_path IN $seen)
                RETURN nxt.structure_path AS path
                LIMIT 1
                """,
                {
                    "p": project,
                    "frontier": frontier,
                    "seen": sorted(changed_set | direct | transitive),
                },
            )
            depth_truncated = bool(beyond)

        # Find affected tests: tests that cover any changed/affected file
        all_impacted = list(changed_set | direct | transitive)
        test_rows = self._store.execute(
            """
            UNWIND $paths AS src_path
            MATCH (t:Entity {structure_project: $p})-[:TESTS]->(s:Entity {structure_project: $p, structure_path: src_path})
            RETURN DISTINCT t.structure_path AS test_file, s.structure_path AS covers
            ORDER BY t.structure_path
            """,
            {"p": project, "paths": all_impacted},
        )
        affected_tests = [
            {"test": str(r["test_file"]), "covers": str(r["covers"]), "via": "name"}
            for r in test_rows
            if r.get("test_file")
        ]
        named = {t["test"] for t in affected_tests}
        for test_path, (dist, covers) in sorted(importing_tests.items()):
            target = _sq._test_selection(test_path)
            if target and target not in named:
                named.add(target)
                via = "changed" if dist == 0 else "imports"
                affected_tests.append({"test": target, "covers": covers, "via": via})

        # Project-level CALLS edges carry no file, so changed files play no part here:
        # outgoing is what this project depends on, incoming is who depends on it.
        xref_rows = self._store.execute(
            """
            MATCH (src:Entity {structure_project: $p, structure_role: 'project'})-[r:CALLS]->(tgt:Entity)
            RETURN tgt.name AS target, r.mechanism AS mechanism
            """,
            {"p": project},
        )
        cross_refs = [
            {"target": str(r["target"]), "mechanism": str(r.get("mechanism", ""))}
            for r in xref_rows
        ]
        dependent_rows = self._store.execute(
            """
            MATCH (dep:Entity {structure_role: 'project'})
                  -[r:CALLS]->(p:Entity {structure_project: $p, structure_role: 'project'})
            WHERE dep.structure_project <> $p
            RETURN DISTINCT dep.structure_project AS project,
                   coalesce(r.mechanism, '') AS mechanism
            ORDER BY project, mechanism
            """,
            {"p": project},
        )
        cross_dependents = [
            {"project": str(r["project"]), "mechanism": str(r.get("mechanism") or "")}
            for r in dependent_rows
        ]

        # Related memories: semantic memories anchored to impacted files
        # One past the cap so the caller can be told more exist (#683).
        related_memories = self.query_linked_memories(
            project, all_impacted, limit=_sq._RELATED_MEMORY_CAP + 1, namespace=namespace
        )
        related_memories_truncated = len(related_memories) > _sq._RELATED_MEMORY_CAP
        related_memories = related_memories[: _sq._RELATED_MEMORY_CAP]

        # Open TODOs at any impacted location. Matched on the todo's own
        # normalized :TodoLocation (exact project + path) rather than the
        # REFERENCES_FILE edge, which resolved only 13 of 77 todos because
        # code_ref mixes workspace- and project-relative forms while the old
        # resolver required the stored path to END WITH the ref.
        #
        # Line and symbol are narrowing detail, never identity: a todo naming a
        # file with no line still surfaces for that file.
        #
        # Namespace is read off the owning :Todo -- locations deliberately carry
        # no copy of it -- and follows the same requested-plus-default rule as
        # list_todos/get_todo so this path cannot leak across silos.
        todo_namespaces = [namespace, _DEFAULT_TODO_NAMESPACE] if namespace else None
        basename_suffix = "('/' + l.path)"
        todo_rows = self._store.execute(
            f"""
            UNWIND $paths AS src_path
            MATCH (t:Todo {{status: 'open'}})-[:HAS_LOCATION]->(l:TodoLocation)
            WHERE l.resolution_status = 'resolved'
              AND (
                    l.path = src_path
                    // A bare filename ("CardPrintingImportService.java") is a
                    // legitimate but underspecified declaration. Match it on
                    // basename only -- narrower than the old blanket ENDS WITH,
                    // which is what made an unrelated ref match any suffix.
                    OR (NOT l.path CONTAINS '/' AND src_path ENDS WITH {basename_suffix})
                  )
              AND (l.project IS NULL OR l.project = $p)
              AND {tenant_scope_cypher("t", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            {row_erasure_gate_cypher("t", "src_path, t")}
            RETURN DISTINCT
                t.uuid     AS uuid,
                t.content  AS content,
                t.priority AS priority,
                t.code_ref AS code_ref,
                src_path   AS file_path
            ORDER BY CASE t.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END
            """,
            {"paths": all_impacted, "p": project, "tenant_namespaces": todo_namespaces},
        )
        open_todos = [
            {
                "uuid": str(r["uuid"]),
                "content": str(r["content"]),
                "priority": str(r["priority"]),
                "code_ref": r.get("code_ref"),
                "file_path": str(r["file_path"]),
            }
            for r in todo_rows
            if r.get("uuid")
        ]

        # Function-level callers via intra-project CALLS edges. One path in one MATCH: FalkorDB 6
        # loses rows when a one-node MATCH after UNWIND is followed by a MATCH that travels from
        # that node. (A single MATCH never reuses a link; caller_file.structure_path <> changed_path
        # already excludes the only case that would.)
        fn_caller_rows = self._store.execute(
            """
            UNWIND $paths AS changed_path
            MATCH (f:Entity {structure_project: $p, structure_path: changed_path})
                  -[:DEFINES]->(callee_sym:Entity {structure_role: 'symbol'})
                  <-[:CALLS]-(caller_sym:Entity {structure_role: 'symbol', structure_project: $p})
                  <-[:DEFINES]-(caller_file:Entity {structure_project: $p})
            WHERE caller_file.structure_path <> changed_path
              AND NOT (caller_file.structure_path IN $paths)
            RETURN DISTINCT
                caller_sym.name AS caller_name,
                caller_sym.symbol_parent AS caller_class,
                caller_file.structure_path AS caller_file,
                callee_sym.name AS callee_name,
                callee_sym.symbol_parent AS callee_class
            ORDER BY caller_file, caller_name
            LIMIT $limit
            """,
            {"p": project, "paths": file_paths, "limit": _sq._FUNCTION_CALLER_CAP + 1},
        )
        function_callers_truncated = len(fn_caller_rows) > _sq._FUNCTION_CALLER_CAP
        fn_caller_rows = fn_caller_rows[: _sq._FUNCTION_CALLER_CAP]
        function_callers = [
            {
                "caller": f"{r['caller_class']}.{r['caller_name']}"
                if r.get("caller_class")
                else str(r["caller_name"]),
                "caller_file": str(r["caller_file"]),
                "callee": f"{r['callee_class']}.{r['callee_name']}"
                if r.get("callee_class")
                else str(r["callee_name"]),
            }
            for r in fn_caller_rows
            if r.get("caller_file")
        ]

        # Coverage qualification: which requested paths are actually in the index, and is the
        # project's index complete? Without this the caller cannot distinguish "nothing
        # depends on this file" from "this file was never scanned".
        indexed = self.which_paths_indexed(project, list(file_paths))
        unindexed = sorted(p for p in file_paths if p not in indexed)
        return {
            "changed": sorted(changed_set),
            "directly_affected": sorted(direct),
            # Nearest first, so a reader that shows only the start keeps the closest files.
            "transitively_affected": sorted(transitive, key=lambda p: (min_hop[p], p)),
            "affected_tests": affected_tests,
            "cross_project_refs": cross_refs,
            "cross_project_dependents": cross_dependents,
            "related_memories": related_memories,
            "related_memories_truncated": related_memories_truncated,
            "open_todos": open_todos,
            "function_callers": function_callers,
            "function_callers_truncated": function_callers_truncated,
            "uncertain_callers": self._uncertain_callers(project, file_paths),
            "max_depth": max_depth,
            "depth_truncated": depth_truncated,
            "unindexed_paths": unindexed,
            "non_file_paths": self._non_file_paths(project, unindexed) if unindexed else {},
            "coverage": self.get_project_coverage(project),
        }
