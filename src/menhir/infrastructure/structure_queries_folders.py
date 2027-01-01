"""Statements a folder-by-folder save needs, see ``menhir.infrastructure.structure_publication``.

Part of StructureGraphWriter; composed by menhir.infrastructure.structure_queries.

Stored state: a directory node, and the project node for the root folder, carries ``folder_digest``.
The project node also carries ``folders_total``, ``folders_pending``, ``structure_revision`` and
``project_rows_digest``. ``write_project`` knows none of them and never runs once ``folders_total`` is
set.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.project_scanner import ProjectScanResult


class FolderSaveMixin:
    """Statements a folder-by-folder save needs."""

    # -- reads, made before the save --------------------------------------------------------

    def saved_by_folder(self, project_name: str) -> bool:
        """Whether the project, or one of that name this save takes over, is saved by folder."""
        rows = self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.folders_total IS NOT NULL
            RETURN count(p) AS found
            """,
            {"name": project_name},
        )
        return bool(rows) and int(rows[0].get("found") or 0) > 0

    def stored_files_and_folders(self, project_name: str, project_id: str | None) -> list[dict[str, Any]]:
        """Every file, document, folder and the project itself, with what tells whether it is current."""
        found: list[dict[str, Any]] = []
        for owner in self._owner_arms("n", project_id):
            found += self.neo4j.execute(
                f"""
                MATCH (n:Entity)
                WHERE {owner} AND n.structure_path IS NOT NULL
                  AND n.structure_role IN ['file', 'entrypoint', 'config', 'test', 'document', 'directory', 'project']
                RETURN n.structure_path AS path, n.structure_role AS role, n.source AS source,
                       n.file_mtime AS mtime, n.folder_digest AS digest, n.symbols_truncated AS truncated,
                       n.project_rows_digest AS project_digest,
                       CASE WHEN n.structure_role = 'directory' THEN n.content END AS content
                """,
                self._owner_params(project_name, project_id),
            )
        return found

    def stored_symbol_paths(self, project_name: str, project_id: str | None, files: list[str]) -> set[str]:
        """The functions and classes stored for *files*."""
        found: set[str] = set()
        for owner in self._owner_arms("f", project_id) if files else ():
            rows = self.neo4j.execute(
                f"""
                UNWIND $paths AS path
                MATCH (f:Entity {{structure_path: path}})-[:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                WHERE {owner}
                  AND {self._joined_symbol_owner(project_id)}
                RETURN sym.structure_path AS symbol
                """,
                {**self._owner_params(project_name, project_id), "paths": files},
            )
            found |= {str(row["symbol"]) for row in rows}
        return found

    def stored_symbol_counts(
        self, project_name: str, project_id: str | None, files: list[str]
    ) -> dict[str, int]:
        """How many functions and classes each of *files* has stored."""
        counts: dict[str, int] = {}
        for owner in self._owner_arms("f", project_id) if files else ():
            rows = self.neo4j.execute(
                f"""
                UNWIND $paths AS path
                MATCH (f:Entity {{structure_path: path}})-[:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                WHERE {owner}
                  AND {self._joined_symbol_owner(project_id)}
                RETURN path, count(sym) AS symbols
                """,
                {**self._owner_params(project_name, project_id), "paths": files},
            )
            counts.update((str(row["path"]), int(row["symbols"])) for row in rows)
        return counts

    # -- writes, made inside a step ---------------------------------------------------------

    def open_folder_save(self, scan: ProjectScanResult, folders: int) -> None:
        """Say the project is being saved. Without a fingerprint no later scan counts as unchanged."""
        self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.structure_project_id = $project_id
            SET p.scan_fingerprint = null,
                p.partial_index = true,
                p.files_discovered = $discovered,
                p.files_eligible = $eligible,
                p.files_indexed = $indexed,
                p.folders_total = $folders
            """,
            {
                "name": scan.name, "project_id": scan.project_id, "folders": folders,
                "discovered": scan.files_discovered, "eligible": scan.files_eligible,
                "indexed": scan.files_indexed,
            },
        )

    def mark_folders_pending(self, scan: ProjectScanResult, pending: int) -> None:
        """End a step that is not the last. The count is checked, so it must stay the last statement."""
        rows = self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.structure_project_id = $project_id
            SET p.folders_pending = $pending,
                p.structure_revision = coalesce(p.structure_revision, 0) + 1
            RETURN count(p) AS updated
            """,
            {"name": scan.name, "project_id": scan.project_id, "pending": pending},
        )
        if not rows or int(rows[0].get("updated", 0)) != 1:
            raise RuntimeError(
                f"Structure save of {scan.name!r} did not address exactly one project node; "
                "refusing publication"
            )

    def mark_folders_saved(self, scan: ProjectScanResult) -> None:
        self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $name, structure_role: 'project'})
            WHERE p.structure_project_id = $project_id
            SET p.folders_pending = 0,
                p.structure_revision = coalesce(p.structure_revision, 0) + 1
            """,
            {"name": scan.name, "project_id": scan.project_id},
        )

    def set_folder_digest(self, project_name: str, path: str, digest: str | None) -> None:
        self.neo4j.execute(
            """
            MATCH (d:Entity {structure_project: $project, structure_path: $path})
            SET d.folder_digest = $digest
            """,
            {"project": project_name, "path": path, "digest": digest},
        )

    def set_folder_digests(self, project_name: str, digests: list[dict[str, str]]) -> None:
        """As `set_folder_digest`, for the ``path`` and ``digest`` of many folders."""
        self.neo4j.execute(
            """
            UNWIND $digests AS row
            MATCH (d:Entity {structure_project: $project, structure_path: row.path})
            SET d.folder_digest = row.digest
            """,
            {"project": project_name, "digests": digests},
        )

    def set_project_rows_digest(self, project_name: str, digest: str) -> None:
        self.neo4j.execute(
            """
            MATCH (p:Entity {structure_project: $project, structure_path: '.'})
            SET p.project_rows_digest = $digest
            """,
            {"project": project_name, "digest": digest},
        )

    def delete_symbols_not_in(
        self, project_name: str, project_id: str | None, keep: dict[str, list[str]]
    ) -> None:
        """Delete the functions of each file in *keep* that are not in its list."""
        if not keep:
            return
        for owner in self._owner_arms("f", project_id):
            # A stale link to another project's symbol belongs to this file. Only unlink it,
            # even when that other symbol has the same path as one we intend to keep.
            self.neo4j.execute(
                f"""
                UNWIND $paths AS path
                MATCH (f:Entity {{structure_path: path}})-[link:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                WHERE {owner}
                  AND NOT coalesce({self._joined_symbol_owner(project_id)}, false)
                DELETE link
                """,
                {**self._owner_params(project_name, project_id), "paths": list(keep)},
            )
            self.neo4j.execute(
                f"""
                UNWIND $files AS file
                MATCH (f:Entity {{structure_path: file.path}})-[:DEFINES]->(sym:Entity {{structure_role: 'symbol'}})
                WHERE {owner}
                  AND {self._joined_symbol_owner(project_id)}
                  AND NOT sym.structure_path IN file.keep
                WITH DISTINCT sym
                OPTIONAL MATCH (dep:Entity)-[:PROOF_USES|STATEMENT_USES]->(sym)
                WHERE ({" OR ".join(self._owner_arms("dep", project_id))})
                SET dep.proof_state = 'pending', dep.proof_artifact = null, dep.proof_generation = null
                WITH DISTINCT sym
                DETACH DELETE sym
                """,
                {
                    **self._owner_params(project_name, project_id),
                    "files": [{"path": path, "keep": symbols} for path, symbols in keep.items()],
                },
            )

    def delete_directories(self, project_name: str, paths: list[str], project_id: str | None) -> None:
        """Delete folders that are gone, and retire one that a memory or todo points at (#910)."""
        for owner in self._owner_arms("d", project_id):
            # A folder that comes back finds its row again, and must not look saved. Writing the
            # label holds off new links to the row until the delete below commits.
            self.neo4j.execute(
                f"MATCH (d:Entity) WHERE {owner} AND d.structure_path IN $paths "
                "SET d:Entity, d.folder_digest = null",
                {**self._owner_params(project_name, project_id), "paths": paths},
            )
        self._retire_rows(
            project_name, project_id,
            "n.structure_role = 'directory' AND n.structure_path IN $paths "
            "AND ((n)<-[:ANCHORED_TO]-() OR (n)<-[:REFERENCES_FILE]-())",
            {"paths": paths},
        )
        for owner in self._owner_arms("d", project_id):
            self.neo4j.execute(
                f"""
                UNWIND $paths AS path
                MATCH (d:Entity {{structure_path: path, structure_role: 'directory'}})
                WHERE {owner}
                DETACH DELETE d
                """,
                {**self._owner_params(project_name, project_id), "paths": paths},
            )

    # -- one part of a folder ---------------------------------------------------------------

    def merge_rows(self, rows: list[dict[str, object]]) -> int:
        """MERGE structure entities other than symbols."""
        return self._merge_entities_batch(rows)

    def write_links(self, project_name: str, rel_type: str, links: list[dict[str, str]]) -> int:
        return self._write_edges_batch(rel_type, links, project_name)

    def delete_links_not_in(
        self, project_name: str, rel_type: str, links: list[dict[str, str]], project_id: str | None,
        *, scanned: list[str] | None, sources: list[str],
    ) -> None:
        """Delete the *rel_type* links of the files *sources* that are not in *links*.

        *scanned*: only those into these files. None: all of them, for a scan no cap cut short.
        """
        self._delete_stale_derived_edges(
            project_name, rel_type, scanned, links, project_id, sources=sources,
        )

    def delete_calls_not_in(
        self, project_name: str, calls: dict[str, list[str]], project_id: str | None
    ) -> None:
        """Delete every call of the functions in *calls* that it does not list."""
        self._delete_stale_call_edges(
            project_name, [{"path": path, "keep": found} for path, found in calls.items()], project_id,
        )

    def delete_role_not_in(
        self, project_name: str, role: str, paths: list[str], project_id: str | None
    ) -> None:
        self._delete_stale_role_entities(project_name, role, paths, project_id)

    def delete_files(self, project_name: str, paths: list[str], project_id: str | None) -> None:
        """Delete files with their functions, but keep the row of one that a memory or todo points at."""
        self._delete_file_entities(project_name, paths, project_id)

    def collect_removed_files(self, project_name: str, project_id: str | None) -> None:
        """Delete the rows of removed files that nothing points at. Only after a complete scan."""
        self._collect_removed_files(project_name, project_id)

    def note_files_changed(
        self, project_name: str, project_id: str | None, *, edited: list[str], unread: list[str]
    ) -> None:
        """Count the edits, and mark the functions of a file that could not be read as old."""
        if edited:
            self._increment_heat(project_name, edited)
        if unread:
            self._mark_symbols_outdated(project_name, unread, project_id)
