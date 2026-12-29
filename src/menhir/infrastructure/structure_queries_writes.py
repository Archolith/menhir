"""Private symbol/entity/edge write helpers used by write_project.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.truth.kinds import SOURCE_CONFIDENCE_AGENT
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.project_identity_binding import NestedTarget
from menhir.infrastructure.project_scanner import (
    ProjectScanResult,
    SymbolEntry,
)
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    StructureNameOwned,
    _name_owner_message,
    _STRUCTURE_NAME_RIVAL_CYPHER,
    _STRUCTURE_PUBLICATION_GUARD_CYPHER,
    structure_name_owners,
)
from menhir.infrastructure.structure_queries_core import (
    STRUCTURE_SOURCE_CONFIDENCE,
    _ENTITY_DEFAULTS,
    _INFERRED_PROJECT_TARGET_CYPHER,
    _inferred_project_id,
    _scrub_signature,
    _symbol_path,
    logger,
)


_CONTAINS_REPO_TARGET_CYPHER = """
    OPTIONAL MATCH (legacy:Entity {
        structure_project: $target_name,
        structure_path: '.',
        structure_role: 'project'
    })
    WITH head(collect(legacy)) AS legacy
    OPTIONAL MATCH (child:Entity {
        structure_project_id: $child_id,
        structure_path: '.',
        structure_role: 'project'
    })
    WHERE $child_id IS NOT NULL
    WITH legacy, head(collect(child)) AS child
    OPTIONAL MATCH (bound:ProjectIdentity {project_id: legacy.structure_project_id})
    WHERE legacy IS NOT NULL AND coalesce(bound.state, 'bound') <> 'superseded'
    WITH legacy, child, head(collect(bound)) AS bound
    OPTIONAL MATCH (qualified:Entity {
        structure_project: $qualified_name,
        structure_path: '.',
        structure_role: 'project'
    })
    WITH legacy, child, bound, head(collect(qualified)) AS qualified
    WITH legacy, child, bound, qualified,
         $resolved AND legacy IS NOT NULL
           AND bound IS NOT NULL
           AND NOT coalesce(legacy.structure_project_id, '') IN $same_root_ids
             AS use_qualified
    CALL {
        WITH child
        WITH child WHERE child IS NOT NULL
        RETURN child AS target
        UNION
        WITH legacy, child, use_qualified
        WITH legacy, child, use_qualified WHERE child IS NULL AND NOT use_qualified AND legacy IS NOT NULL
        SET legacy.structure_project = $target_name,
            legacy.structure_role = 'project',
            legacy.name = $target_name,
            legacy.structure_project_id = coalesce(
                legacy.structure_project_id, $target_project_id
            ),
            legacy.identity_source = coalesce(legacy.identity_source, 'inferred')
        RETURN legacy AS target
        UNION
        WITH legacy, child, use_qualified
        WITH legacy, child, use_qualified WHERE child IS NULL AND NOT use_qualified AND legacy IS NULL
        MERGE (target:Entity { structure_project_id: $target_project_id, structure_path: '.' })
        ON CREATE SET
            target.uuid = $uuid,
            target.identity_source = 'inferred',
            target.content = $target_name,
            target.type = 'SEMANTIC',
            target.scope = 'PERSISTENT',
            target.source = 'project-scan',
            target.source_confidence = $sc_inferred,
            target.user_flagged = false,
            target.group_id = '',
            target.session_id = $session_id,
            target.user_id = $user_id,
            target.created_at = $now,
            target.last_accessed = $now
        SET target.structure_project = $target_name,
            target.structure_role = 'project',
            target.name = $target_name,
            target.structure_project_id = coalesce(
                target.structure_project_id, $target_project_id
            ),
            target.identity_source = coalesce(target.identity_source, 'inferred')
        RETURN target
        UNION
        WITH legacy, child, qualified, use_qualified
        WITH child, qualified, use_qualified WHERE child IS NULL AND use_qualified AND qualified IS NOT NULL
        SET qualified.structure_project = $qualified_name,
            qualified.structure_role = 'project',
            qualified.name = $qualified_name,
            qualified.structure_project_id = coalesce(
                qualified.structure_project_id, $qualified_project_id
            ),
            qualified.identity_source = coalesce(qualified.identity_source, 'inferred')
        RETURN qualified AS target
        UNION
        WITH child, qualified, use_qualified
        WITH child, qualified, use_qualified WHERE child IS NULL AND use_qualified AND qualified IS NULL
        MERGE (target:Entity { structure_project_id: $qualified_project_id, structure_path: '.' })
        ON CREATE SET
            target.uuid = $uuid,
            target.identity_source = 'inferred',
            target.content = $qualified_name,
            target.type = 'SEMANTIC',
            target.scope = 'PERSISTENT',
            target.source = 'project-scan',
            target.source_confidence = $sc_inferred,
            target.user_flagged = false,
            target.group_id = '',
            target.session_id = $session_id,
            target.user_id = $user_id,
            target.created_at = $now,
            target.last_accessed = $now
        SET target.structure_project = $qualified_name,
            target.structure_role = 'project',
            target.name = $qualified_name,
            target.structure_project_id = coalesce(
                target.structure_project_id, $qualified_project_id
            ),
            target.identity_source = coalesce(target.identity_source, 'inferred')
        RETURN target
    }
    WITH target
"""


def _scrub_row_content(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Credential-scrub the free text (descriptions, docstrings) of structure rows before storage."""
    return [{**row, "content": str(ensure_scrubbed(row.get("content") or ""))} for row in rows]


class StructureWritesMixin:
    """Private symbol/entity/edge write helpers used by write_project."""

    #: Rows sent in one statement. A project at the file cap has tens of thousands of symbols and
    #: edges; one parameter list of that size alone can exhaust a small Neo4j heap. The chunks share
    #: the publication's transaction, so a reader still sees all of them or none. FalkorDB publishes
    #: as one composed command and turns this off.
    _rows_per_statement: int | None = 2000

    def _row_chunks(self, rows: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
        size = self._rows_per_statement or max(len(rows), 1)
        for start in range(0, len(rows), size):
            yield rows[start:start + size]

    # ------------------------------------------------------------------
    # Private — symbol writes
    # ------------------------------------------------------------------

    def _write_symbols(
        self,
        symbols: list[SymbolEntry],
        truncated_files: list[str],
        project_name: str,
        *,
        project_id: str | None,
        session_id: str,
        user_id: str,
        now: str,
        changed_paths: set[str] | None = None,
    ) -> tuple[int, int]:
        """Delete stale symbol nodes for a project and write fresh ones.

        If ``changed_paths`` is None (first scan / force), all symbols are replaced.
        If provided, only symbols belonging to those files are touched — symbols
        for unchanged files are left in place.

        Returns (entity_count, edge_count).
        """
        logger.debug(
            "write_symbols: project=%s symbols=%d truncated=%d incremental=%s",
            project_name,
            len(symbols),
            len(truncated_files),
            f"{len(changed_paths)} files" if changed_paths is not None else "full",
        )

        if changed_paths is None:
            # Full replace — delete all existing symbols for the project.
            #
            # #99 applies here too, and this is the sharpest instance of it in the file: the
            # statement carries no path filter, so keyed on the display name alone a first scan
            # (or any `force`) deleted every symbol row answering to that name, whichever identity
            # owned it. The issue enumerated six helpers and missed this one and its incremental
            # sibling below; the invariant is what binds, not the list.
            for owner in self._owner_arms("sym", project_id):
                self.neo4j.execute(
                    f"""
                    MATCH (sym:Entity {{structure_role: 'symbol'}})
                    WHERE {owner}
                    DETACH DELETE sym
                    """,
                    self._owner_params(project_name, project_id),
                )
            symbols_to_write = symbols
        else:
            # Incremental — only delete symbols for files that changed
            if changed_paths:
                for owner in self._owner_arms("f", project_id):
                    self.neo4j.execute(
                        f"""
                        UNWIND $paths AS path
                        MATCH (f:Entity {{structure_path: path}})
                        WHERE {owner}
                        MATCH (f)-[:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                        WHERE {self._joined_symbol_owner(project_id)}
                        DETACH DELETE sym
                        """,
                        {
                            **self._owner_params(project_name, project_id),
                            "paths": list(changed_paths),
                        },
                    )
            symbols_to_write = [s for s in symbols if s.file_path in changed_paths]

        # Mark the files whose symbols a cap left out. A changed file that is whole again loses the
        # mark, so its symbols are not reported as cut short for ever.
        truncated = set(truncated_files)
        self.mark_truncated_files(
            project_name,
            {path: path in truncated for path in sorted(truncated if changed_paths is None else changed_paths)},
        )

        return self.merge_symbols(
            symbols_to_write, structure_project=project_name, structure_project_id=project_id,
            session_id=session_id, user_id=user_id, now=now,
        )

    def mark_truncated_files(self, project_name: str, truncated: dict[str, bool]) -> None:
        """Record for each path whether a cap left out some of its symbols."""
        marks = [{"path": path, "truncated": cut} for path, cut in truncated.items()]
        if marks:
            self.neo4j.execute(
                """
                UNWIND $marks AS mark
                MATCH (f:Entity {structure_project: $project, structure_path: mark.path})
                SET f.symbols_truncated = mark.truncated
                """,
                {"project": project_name, "marks": marks},
            )

    def merge_symbols(self, symbols: list[SymbolEntry], *, structure_project: str, **stamps: str | None) -> tuple[int, int]:
        """MERGE *symbols* and the DEFINES edges from their files. Returns (entities, edges)."""
        if not symbols:
            return 0, 0
        entity_count = self._merge_symbols_batch([
            {
                "uuid": str(uuid4()),
                "structure_project": structure_project,
                "structure_path": _symbol_path(sym),
                "structure_role": "symbol",
                "name": sym.name,
                "content": sym.docstring[:120] if sym.docstring else "",
                "symbol_kind": sym.kind,
                "symbol_line": sym.line_no,
                "symbol_signature": _scrub_signature(sym.signature),
                "symbol_parent": sym.parent,
                "symbol_decorator": sym.decorator,
                **stamps,
            }
            for sym in symbols
        ])
        edge_count = self._write_edges_batch(
            "DEFINES",
            [{"source_path": sym.file_path, "target_path": _symbol_path(sym)} for sym in symbols],
            structure_project,
        )
        return entity_count, edge_count

    # ------------------------------------------------------------------
    # Private — entity writes
    # ------------------------------------------------------------------

    def _merge_entity(
        self,
        *,
        structure_project: str,
        structure_path: str,
        structure_role: str,
        name: str,
        content: str,
        session_id: str,
        user_id: str,
        now: str,
        extra: dict[str, Any] | None = None,
        structure_project_id: str | None = None,
        claim: IdentityClaim | None = None,
    ) -> None:
        native = dialect_for(self.neo4j).native
        if native and (claim is None or claim.project_id != structure_project_id):
            raise StaleStructureScan("Native document publication requires the target project's identity claim")
        content = str(ensure_scrubbed(content))
        if extra and isinstance(extra.get("indexed_description"), str):
            extra = {**extra, "indexed_description": str(ensure_scrubbed(extra["indexed_description"]))}
        props = {
            **_ENTITY_DEFAULTS,
            "structure_project": structure_project,
            "structure_project_id": structure_project_id,
            "structure_path": structure_path,
            "structure_role": structure_role,
            "name": name,
            "content": content,
            "session_id": session_id,
            "user_id": user_id,
            "created_at": now,
            "last_accessed": now,
        }
        if extra:
            props.update(extra)

        query = """
            MERGE (n:Entity {structure_project: $sp, structure_path: $spath})
            ON CREATE SET n += $props, n.uuid = $uuid
            ON MATCH SET n += $extra, n.content = $content, n.last_accessed = $now,
                         n.structure_role = $role, n.name = $name,
                         n.structure_project_id = coalesce($spid, n.structure_project_id),
                         n.group_id = coalesce(n.group_id, ''),
                         n.summary = coalesce(n.summary, '')
            """
        params = {
            "sp": structure_project,
            "spath": structure_path,
            "spid": structure_project_id,
            "uuid": str(uuid4()),
            "props": props,
            "extra": extra or {},
            "content": content,
            "now": now,
            "role": structure_role,
            "name": name,
        }
        if native:
            params.update({
                "project_id": claim.project_id, "host": claim.host, "root_key": claim.root_key,
                "identity_generation": claim.generation, "scan_generation": None,
                "structure_name": structure_project,
            })
            # No name lock on FalkorDB: this store runs write commands one at a time, so the
            # rival-owner check and the write are one command and no rival can commit in between.
            query = (
                _STRUCTURE_PUBLICATION_GUARD_CYPHER
                + _STRUCTURE_NAME_RIVAL_CYPHER
                + " WITH p "
                + query
                + " RETURN n.uuid AS uuid"
            )
        rows = self.neo4j.execute(query, params)
        if native and not rows:
            owners = structure_name_owners(self.neo4j, structure_project, claim.project_id)
            if owners:
                raise StructureNameOwned(
                    _name_owner_message(structure_project, claim.project_id, owners)
                )
            raise StaleStructureScan(
                f"Refusing stale document publication for {structure_project_id}: identity changed. "
                "Settle identity before writing."
            )

    def _merge_entities_batch(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        rows = _scrub_row_content(rows)
        query = """
            UNWIND $rows AS row
            MERGE (n:Entity {structure_project: row.structure_project, structure_path: row.structure_path})
            ON CREATE SET
                n.uuid = row.uuid,
                n.name = row.name,
                n.content = row.content,
                n.summary = '',
                n.type = 'SEMANTIC',
                n.scope = 'PERSISTENT',
                n.source = 'project-scan',
                n.source_confidence = $sc,
                n.user_flagged = false,
                n.group_id = '',
                n.structure_role = row.structure_role,
                n.structure_project = row.structure_project,
                n.structure_project_id = row.structure_project_id,
                n.structure_path = row.structure_path,
                n.file_mtime = coalesce(row.file_mtime, 0.0),
                n.structure_stack_root = row.structure_stack_root,
                n.structure_test_runner = row.structure_test_runner,
                n.hot_count = 0,
                n.session_id = row.session_id,
                n.user_id = row.user_id,
                n.created_at = row.now,
                n.last_accessed = row.now
            ON MATCH SET
                n.structure_project_id = coalesce(row.structure_project_id, n.structure_project_id),
                n.content = row.content,
                n.summary = coalesce(n.summary, ''),
                n.last_accessed = row.now,
                n.structure_role = row.structure_role,
                n.name = row.name,
                n.file_mtime = coalesce(row.file_mtime, n.file_mtime),
                n.structure_stack_root = row.structure_stack_root,
                n.structure_test_runner = row.structure_test_runner
            """
        for chunk in self._row_chunks(rows):
            self.neo4j.execute(query, {"rows": chunk, "sc": STRUCTURE_SOURCE_CONFIDENCE})
        return len(rows)

    def _merge_symbols_batch(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        rows = _scrub_row_content(rows)
        query = """
            UNWIND $rows AS row
            MERGE (n:Entity {structure_project: row.structure_project, structure_path: row.structure_path})
            ON CREATE SET
                n.uuid = row.uuid,
                n.name = row.name,
                n.content = row.content,
                n.type = 'SEMANTIC',
                n.scope = 'PERSISTENT',
                n.source = 'project-scan',
                n.source_confidence = $sc,
                n.user_flagged = false,
                n.group_id = '',
                n.summary = '',
                n.structure_role = row.structure_role,
                n.structure_project = row.structure_project,
                n.structure_project_id = row.structure_project_id,
                n.structure_path = row.structure_path,
                n.symbol_kind = row.symbol_kind,
                n.symbol_line = row.symbol_line,
                n.symbol_signature = row.symbol_signature,
                n.symbol_parent = row.symbol_parent,
                n.symbol_decorator = row.symbol_decorator,
                n.session_id = row.session_id,
                n.user_id = row.user_id,
                n.created_at = row.now,
                n.last_accessed = row.now
            ON MATCH SET
                n.structure_project_id = coalesce(row.structure_project_id, n.structure_project_id),
                n.content = row.content,
                n.summary = coalesce(n.summary, ''),
                n.last_accessed = row.now,
                n.name = row.name,
                n.symbol_kind = row.symbol_kind,
                n.symbol_line = row.symbol_line,
                n.symbol_signature = row.symbol_signature,
                n.symbol_parent = row.symbol_parent,
                n.symbol_decorator = row.symbol_decorator
            """
        for chunk in self._row_chunks(rows):
            self.neo4j.execute(query, {"rows": chunk, "sc": STRUCTURE_SOURCE_CONFIDENCE})
        return len(rows)

    # ------------------------------------------------------------------
    # Private — edge writes
    # ------------------------------------------------------------------

    def _build_contains_edges(self, scan: ProjectScanResult) -> list[dict[str, str]]:
        """Build CONTAINS edge list from project→dirs and dirs→files."""
        edges: list[dict[str, str]] = []

        # Project → top-level dirs
        for d in scan.directories:
            parent = "/".join(d.rel_path.rstrip("/").split("/")[:-1])
            source_path = parent if parent else "."
            edges.append({"source_path": source_path, "target_path": d.rel_path})

        # Dir → files
        for f in scan.files:
            parts = f.rel_path.replace("\\", "/").split("/")
            if len(parts) > 1:
                parent_dir = "/".join(parts[:-1])
            else:
                parent_dir = "."
            edges.append({"source_path": parent_dir, "target_path": f.rel_path})

        return edges

    @property
    def _dialect(self) -> CypherDialect:
        return dialect_for(self.neo4j)

    @property
    def _edge_clock_expression(self) -> str:
        return self._dialect.now("now")

    def _write_edges_batch(
        self,
        rel_type: str,
        edges: list[dict[str, str]],
        project_name: str,
    ) -> int:
        if not edges:
            return 0
        # Neo4j doesn't support parameterized relationship types, so we use
        # separate queries per type (all are known at compile time).
        query = f"""
            UNWIND $edges AS edge
            MATCH (a:Entity {{structure_project: $project, structure_path: edge.source_path}})
            MATCH (b:Entity {{structure_project: $project, structure_path: edge.target_path}})
            MERGE (a)-[r:{rel_type}]->(b)
            ON CREATE SET r.source = 'project-scan', r.created_at = {self._edge_clock_expression}
            RETURN count(r) AS cnt
        """
        params: dict[str, Any] = {"project": project_name}
        params.update(dialect_for(self.neo4j).now_params("now"))
        written = 0
        for chunk in self._row_chunks(edges):
            rows = self.neo4j.execute(query, {**params, "edges": chunk})
            written += int(rows[0].get("cnt", 0)) if rows else 0
        return written

    def _write_calls_edge(
        self,
        source_project: str,
        ref: Any,
        session_id: str,
        user_id: str,
        now: str,
    ) -> None:
        """Write a CALLS edge between two project entities, one per mechanism (#908).

        Creates the target project entity if it doesn't exist yet.
        """
        self.neo4j.execute(
            _INFERRED_PROJECT_TARGET_CYPHER
            + f"""
            MATCH (source:Entity {{structure_project: $source_name, structure_path: '.', structure_role: 'project'}})
            MERGE (source)-[r:CALLS {{mechanism: $mechanism}}]->(target)
            ON CREATE SET r.source = 'project-scan', r.evidence = $evidence, r.created_at = {self._edge_clock_expression}
            ON MATCH SET r.evidence = $evidence
            """,
            {
                "source_name": source_project,
                "target_name": ref.target_project,
                "uuid": str(uuid4()),
                "target_project_id": _inferred_project_id(ref.target_project),
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
                "mechanism": ref.mechanism,
                "evidence": ref.evidence,
                "sc_inferred": SOURCE_CONFIDENCE_AGENT,
            },
        )

    def _write_contains_repo_edge(
        self,
        umbrella_project: str,
        nested: Any,
        session_id: str,
        user_id: str,
        now: str,
        target: NestedTarget | None = None,
    ) -> None:
        """Write the one CONTAINS_REPO edge from an umbrella to a nested repository.

        Deliberately NOT `CONTAINS`: that is the within-repo project→directory→file chain that
        `blast_radius` traverses, and reusing it would let impact analysis cross a repository
        boundary -- reintroducing in edge form the coupling the scan boundary removes. Also not
        `CALLS`, which means a runtime/import dependency; containing a repo implies no such
        thing.

        *target* is the resolution for the nested folder. A resolved child project row is linked
        as it is; an unresolved path keeps the inferred placeholder behaviour, under the qualified
        `<umbrella>/<rel_path>` name when a same-named row belongs to another bound identity.
        """
        qualified_name = f"{umbrella_project}/{nested.rel_path}"
        # Keyed on rel_path: the same nested path has one edge, and any older one is replaced.
        self.neo4j.execute(
            _CONTAINS_REPO_TARGET_CYPHER
            + f"""
            MATCH (source:Entity {{
                structure_project: $source_name,
                structure_path: '.',
                structure_role: 'project'
            }})
            OPTIONAL MATCH (source)-[old_link:CONTAINS_REPO {{rel_path: $rel_path}}]->(other)
            WHERE other <> target
            WITH source, target, collect(old_link) AS old_links
            FOREACH (stale IN [x IN old_links WHERE x IS NOT NULL] | DELETE stale)
            WITH source, target
            MERGE (source)-[r:CONTAINS_REPO {{rel_path: $rel_path}}]->(target)
            ON CREATE SET r.source = 'project-scan', r.created_at = {self._edge_clock_expression}
            """,
            {
                "source_name": umbrella_project,
                "target_name": nested.name,
                "rel_path": nested.rel_path,
                "qualified_name": qualified_name,
                "uuid": str(uuid4()),
                "target_project_id": _inferred_project_id(nested.name),
                "qualified_project_id": _inferred_project_id(qualified_name),
                "child_id": target.child_id if target else None,
                "same_root_ids": list(target.same_root_ids) if target else [],
                "resolved": target is not None,
                "session_id": session_id,
                "user_id": user_id,
                "now": now,
                "sc_inferred": SOURCE_CONFIDENCE_AGENT,
            },
        )
