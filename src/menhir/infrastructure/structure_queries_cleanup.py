"""Stale-entity and stale-edge cleanup delegates used by write_project.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.
"""

from __future__ import annotations

from typing import Any


class CleanupMixin:
    """Stale-entity and stale-edge cleanup delegates used by write_project."""

    def _delete_file_entities(
        self, project_name: str, rel_paths: list[str], project_id: str | None = None
    ) -> None:
        """Retire file Entity rows for files removed from the project (#910).

        A retired row keeps its memory and todo links; step 13c collects it once nothing points at it.
        """
        self._retire_rows(project_name, project_id, "n.structure_path IN $paths", {"paths": rel_paths})

    def _delete_stale_role_entities(
        self, project_name: str, role: str, keep_paths: list[str],
        project_id: str | None = None, *, source: str | None = None,
    ) -> int:
        """Delete entities of *role* whose `structure_path` is absent from the current scan.

        An EMPTY `keep_paths` acts on every entity of *role*, and that is deliberate. Callers
        must first establish that the scan was complete (`not scan.partial_index`); given a
        complete scan, "found none" is a real answer and the only way to represent a project
        that stopped exposing anything. Guarding on emptiness instead made zero permanently
        unreachable -- see the archolith endpoint accumulation in `write_project` step 5b.

        Scanner-written `document` rows (*role* is `document` and *source* is not None) are
        retired instead of deleted so memory and todo links survive (#910). Every other role is
        still DETACH DELETEd.

        *source* narrows the prune to entities with that `source` label. The `document` role is
        shared by scanner-written orientation docs (`project-scan`, repo-relative paths) and
        `ingest_document` docs (`document-ingest`, absolute-path keys); only the former are the
        scan's to prune.
        """
        if role == "document" and source is not None:
            return self._retire_rows(
                project_name,
                project_id,
                "n.structure_role = $role AND NOT (n.structure_path IN $keep) AND n.source = $source",
                {"role": role, "keep": keep_paths, "source": source},
            )
        source_clause = " AND n.source = $source" if source is not None else ""
        deleted = 0
        for owner in self._owner_arms("n", project_id):
            rows = self.neo4j.execute(
                f"""
                MATCH (n:Entity {{structure_role: $role}})
                WHERE {owner}
                  AND NOT (n.structure_path IN $keep){source_clause}
                DETACH DELETE n
                RETURN count(*) AS deleted
                """,
                {
                    **self._owner_params(project_name, project_id),
                    "role": role,
                    "keep": keep_paths,
                    **({"source": source} if source is not None else {}),
                },
            )
            deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return deleted

    def _delete_stale_role_entities_multi(
        self, project_name: str, roles: list[str], keep_paths: list[str],
        project_id: str | None = None,
    ) -> int:
        """Retire entities across several roles whose path is absent from the current scan.

        Files span four roles (`file`/`entrypoint`/`config`/`test`) and a single scan path
        may be classified into any of them, so the keep-set must be applied across all four
        at once -- pruning role by role would retire a file that merely changed role between
        scans (e.g. `app.py` reclassified from `file` to `entrypoint`).

        Same anti-footgun: an empty keep-list retires nothing.
        """
        if not keep_paths:
            return 0
        return self._retire_rows(
            project_name,
            project_id,
            "n.structure_role IN $roles AND NOT (n.structure_path IN $keep)",
            {"roles": roles, "keep": keep_paths},
        )

    def _delete_stale_derived_edges(
        self,
        project_name: str,
        rel_type: str,
        scanned_paths: list[str] | None,
        current: list[dict[str, str]],
        project_id: str | None = None,
        *,
        sources: list[str] | None = None,
    ) -> int:
        """Delete `rel_type` edges between scanned files that this scan no longer derives (#680).

        Only edges from a file in `sources` (default: every scanned file) into a file in
        `scanned_paths` are candidates. The scan read every such source and saw every such
        target, so absence from `current` is evidence the edge is gone -- even on a capped scan,
        where an edge into a file the cap dropped stays untouched. A file the scan listed but
        could not read is left out of `sources`, so its stored edges survive. When no cap dropped a file,
        `scanned_paths` may be None: then a target the scan did not see is gone, and `sources` is required. Relationships only; nodes are pruned elsewhere. One keep set per relationship
        type: a test's TESTS edge must not keep a dropped IMPORTS edge to the same file alive.
        """
        if rel_type not in ("IMPORTS", "TESTS"):
            raise ValueError(f"not a derived file edge: {rel_type}")
        # Each source carries its own keep list: one list of every edge in the project was compared
        # in full for each stored edge, 135 s at 5,000 files on Neo4j (#1487).
        keep: dict[str, set[str]] = {}
        for edge in current:
            keep.setdefault(edge["source_path"], set()).add(edge["target_path"])
        rows_in = [
            {"path": path, "keep": sorted(keep.get(path, ()))}
            for path in (scanned_paths or [] if sources is None else sources)
        ]
        # `b` has no label on purpose. With `:Entity`, Neo4j can start from the path index on `b` and
        # visit every scanned file once per source: minutes at 5,000 files. An entity file links only to
        # entities; snapshot nodes have these edges only among themselves.
        # `$scanned` comes after the WITH so that only a link about to go is looked up in it. It holds every
        # file of the project: checked for each stored link, a folder of Linux took minutes. Sending it at all
        # takes seconds there.
        only_scanned = "" if scanned_paths is None else "WITH r, b WHERE b.structure_path IN $scanned"
        deleted = 0
        for owner in self._owner_arms("a", project_id):
            rows = self.neo4j.execute(
                f"""
                UNWIND $sources AS source
                MATCH (a:Entity {{structure_path: source.path}})
                WHERE {owner}
                MATCH (a)-[r:{rel_type}]->(b)
                WHERE NOT b.structure_path IN source.keep
                {only_scanned}
                DELETE r
                RETURN count(*) AS deleted
                """,
                {
                    **self._owner_params(project_name, project_id),
                    "sources": rows_in,
                    **({} if scanned_paths is None else {"scanned": scanned_paths}),
                },
            )
            deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return deleted

    def _delete_stale_call_edges(
        self,
        project_name: str,
        callers: list[dict[str, Any]],
        project_id: str | None = None,
    ) -> int:
        """Delete function CALLS edges this scan no longer derives (#908).

        *callers* are `{path, keep}` rows: a function in the scan and the callees found for it. A call
        can move although the files at its two ends did not change (a re-export, a base class or a type
        elsewhere did), so every one is checked, not only those in changed files. Call this only after a
        scan that read every file. As in `_write_edges_batch`, a rows limit applies per statement.
        """
        # `b` has no label on purpose: with `:Entity`, Neo4j can start from the path index on `b`.
        deleted = 0
        for owner in self._owner_arms("a", project_id):
            for chunk in self._row_chunks(callers):
                rows = self.neo4j.execute(
                    f"""
                    UNWIND $callers AS caller
                    MATCH (a:Entity {{structure_path: caller.path}})
                    WHERE {owner}
                    MATCH (a)-[r:CALLS]->(b)
                    WHERE NOT b.structure_path IN caller.keep
                    DELETE r
                    RETURN count(*) AS deleted
                    """,
                    {**self._owner_params(project_name, project_id), "callers": chunk},
                )
                deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return deleted

    def _delete_stale_project_call_edges(
        self, project_name: str, keep: list[str], project_id: str | None = None
    ) -> int:
        """Delete project-to-project CALLS edges the scan no longer finds (#908).

        *keep* holds `mechanism:project` keys. The relationship only: the other project keeps its node.
        """
        deleted = 0
        reference_key = self._dialect.join_text(
            ["coalesce(toString(r.mechanism), '')", "':'", "coalesce(toString(target.structure_project), '')"]
        )
        for owner in self._owner_arms("p", project_id):
            rows = self.neo4j.execute(
                f"""
                MATCH (p:Entity {{structure_path: '.', structure_role: 'project'}})
                      -[r:CALLS {{source: 'project-scan'}}]->(target)
                WHERE {owner}
                  AND NOT (({reference_key}) IN $keep)
                DELETE r
                RETURN count(*) AS deleted
                """,
                {**self._owner_params(project_name, project_id), "keep": keep},
            )
            deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return deleted

    def _mark_symbols_outdated(
        self, project_name: str, paths: list[str], project_id: str | None = None
    ) -> None:
        """Have the next scan that sees *paths* rewrite their symbols, and until then report them as cut."""
        for owner in self._owner_arms("f", project_id):
            self.neo4j.execute(
                f"""
                UNWIND $paths AS path
                MATCH (f:Entity {{structure_path: path}})
                WHERE {owner}
                SET f.file_mtime = 0.0, f.symbols_truncated = true
                """,
                {**self._owner_params(project_name, project_id), "paths": paths},
            )

    def _delete_stale_contains_repo_edges(
        self, project_name: str, keep_rel_paths: list[str],
        project_id: str | None = None,
    ) -> int:
        """Delete CONTAINS_REPO edges whose `rel_path` is absent from the current scan.

        Deletes the RELATIONSHIP only, never the child project entity: the child is its own
        project with its own ingest, and an umbrella that stops containing it says nothing
        about whether it still exists. An empty keep-list is meaningful on a complete scan --
        an umbrella whose sub-repos were all removed contains none.
        """
        deleted = 0
        for owner in self._owner_arms("p", project_id):
            rows = self.neo4j.execute(
                f"""
                MATCH (p:Entity {{structure_path: '.', structure_role: 'project'}})
                      -[r:CONTAINS_REPO]->()
                WHERE {owner}
                  AND NOT coalesce(r.rel_path, '') IN $keep
                DELETE r
                RETURN count(*) AS deleted
                """,
                {**self._owner_params(project_name, project_id), "keep": keep_rel_paths},
            )
            deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return deleted

    def _delete_stale_directories(
        self, project_name: str, keep_paths: list[str],
        project_id: str | None = None,
    ) -> int:
        """Retire linked directory entities, then delete directory entities absent from the scan.

        File entities are pruned via `_delete_file_entities` off the stored-mtime diff, but
        directories carry no mtime and so had no pruning path at all -- they accumulated
        forever. Making nested repos a scan boundary exposed how bad that is: the `archolith`
        umbrella dropped from 1,977 files to 8 while keeping 7,103 directory entities and
        7,066 CONTAINS edges describing subtrees it no longer indexes.

        Anti-footgun: an EMPTY `keep_paths` deletes nothing. A scan that legitimately finds no
        directories is indistinguishable here from a scan that failed to populate them, and
        wiping a project's entire directory tree on the strength of an empty list is not a
        risk worth taking for a case that saves nothing.
        """
        if not keep_paths:
            return 0
        retired = self._retire_rows(
            project_name,
            project_id,
            "n.structure_role = 'directory' AND NOT (n.structure_path IN $keep) "
            "AND ((n)<-[:ANCHORED_TO]-() OR (n)<-[:REFERENCES_FILE]-())",
            {"keep": keep_paths},
        )
        deleted = 0
        for owner in self._owner_arms("d", project_id):
            rows = self.neo4j.execute(
                f"""
                MATCH (d:Entity {{structure_role: 'directory'}})
                WHERE {owner}
                  AND NOT (d.structure_path IN $keep)
                WITH d, count(*) AS _
                DETACH DELETE d
                RETURN count(*) AS deleted
                """,
                {**self._owner_params(project_name, project_id), "keep": keep_paths},
            )
            deleted += int(rows[0].get("deleted", 0)) if rows else 0
        return retired + deleted

    def _increment_heat(self, project_name: str, rel_paths: list[str]) -> None:
        """Increment hot_count on file entities that changed in this scan."""
        self.neo4j.execute(
            """
            UNWIND $paths AS path
            MATCH (n:Entity {structure_project: $project, structure_path: path})
            WHERE n.structure_role IN ['file', 'entrypoint', 'config', 'test']
            SET n.hot_count = coalesce(n.hot_count, 0) + 1
            """,
            {"project": project_name, "paths": rel_paths},
        )
