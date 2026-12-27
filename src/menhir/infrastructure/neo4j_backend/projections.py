"""Projection lifecycle, snapshot receipts, and structural-entity resolution.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle

from typing import Any


class ProjectionMixin:
    """Projection lifecycle, snapshot receipts, and structural-entity resolution."""

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> ProjectionLifecycle:
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )

        if commit_timeout_s is not None:
            return ProjectionLifecycleRepository(self._store, commit_timeout_s=commit_timeout_s)
        return ProjectionLifecycleRepository(self._store)

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        from menhir.infrastructure.ingest_receipt_inventory import read_snapshot_receipts

        return read_snapshot_receipts(
            self._store,
            namespaces,
            max_embedding_failures=max_embedding_failures,
            embedding_model=embedding_model,
        )

    def read_graphiti_coverage(
        self,
        namespaces: list[str],
        *,
        declared_version: str,
    ) -> Any:
        from menhir.infrastructure.ingest_receipt_inventory import read_graphiti_coverage

        return read_graphiti_coverage(
            self._store,
            namespaces,
            declared_version=declared_version,
        )

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.structural_anchoring import resolve_structural_entities

        results = resolve_structural_entities(
            self._store,
            file_paths,
            project_filter=project,
        )
        return results if limit is None else results[: int(limit)]

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.structural_anchoring import create_anchor_edges

        semantic_uuids = [memory_uuid] if isinstance(memory_uuid, str) else list(memory_uuid)
        return create_anchor_edges(
            self._store,
            semantic_uuids,
            structural_uuids,
            anchor_source=source,
            weight=confidence,
            max_edges=max_edges,
        )

    def mark_structure_files_dirty_detail(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[int, str | None]:
        if project is None:
            query = """
            MATCH (f:Entity {structure_role: 'file'})
            WHERE f.structure_path IN $paths
            WITH collect(f) AS files,
                 collect(DISTINCT f.structure_project) AS projects,
                 count(DISTINCT coalesce(f.structure_project, '')) AS nproj
            FOREACH (f IN CASE WHEN nproj = 1 THEN files ELSE [] END |
                SET f.structure_dirty = true,
                    f.dirty_at = datetime(),
                    f.last_event_op = $op,
                    f.last_event_after_hash = $after_hash,
                    f.last_event_mtime = $mtime,
                    f.last_event_source_client = $source_client
            )
            RETURN CASE WHEN nproj = 1 THEN size(files) ELSE 0 END AS matched,
                   CASE WHEN nproj = 1 THEN head(projects) ELSE null END AS matched_project
            """
        else:
            query = """
            UNWIND $paths AS p
            MATCH (f:Entity {structure_role: 'file', structure_path: p})
            WHERE f.structure_project = $project
            SET f.structure_dirty = true,
                f.dirty_at = datetime(),
                f.last_event_op = $op,
                f.last_event_after_hash = $after_hash,
                f.last_event_mtime = $mtime,
                f.last_event_source_client = $source_client
            RETURN count(f) AS matched
            """
        rows = self._store.execute(
            query,
            params={
                "paths": paths,
                "project": project,
                "op": op,
                "after_hash": after_hash,
                "mtime": mtime,
                "source_client": source_client,
            },
        )
        if not rows:
            return 0, None
        row = rows[0]
        matched = int(row.get("matched") or 0)
        if matched <= 0:
            return 0, None
        matched_project = row.get("matched_project") if project is None else project
        return matched, (str(matched_project) if matched_project else None)

    def mark_structure_files_dirty(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> int:
        return self.mark_structure_files_dirty_detail(
            paths, project, op, after_hash, mtime, source_client
        )[0]

    def mark_structure_files_dirty_unknown_project_detail(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int, str | None]:
        rows = self._store.execute(
            """
            // structure_path IS NOT NULL lets the (project, path) index serve this; without it: label scan
            WITH EXISTS {
                MATCH (k:Entity {structure_project: $project}) WHERE k.structure_path IS NOT NULL
            } AS known
            CALL {
                WITH known
                MATCH (f:Entity {structure_role: 'file'})
                WHERE NOT known AND f.structure_path IN $paths
                RETURN collect(f) AS files,
                       collect(DISTINCT f.structure_project) AS projects,
                       count(DISTINCT coalesce(f.structure_project, '')) AS nproj
            }
            FOREACH (f IN CASE WHEN nproj = 1 THEN files ELSE [] END |
                SET f.structure_dirty = true,
                    f.dirty_at = datetime(),
                    f.last_event_op = $op,
                    f.last_event_after_hash = $after_hash,
                    f.last_event_mtime = $mtime,
                    f.last_event_source_client = $source_client
            )
            RETURN known,
                   CASE WHEN nproj = 1 THEN size(files) ELSE 0 END AS matched,
                   CASE WHEN nproj = 1 THEN head(projects) ELSE null END AS matched_project
            """,
            params={
                "paths": paths,
                "project": project,
                "op": op,
                "after_hash": after_hash,
                "mtime": mtime,
                "source_client": source_client,
            },
        )
        if not rows:
            return False, 0, None
        row = rows[0]
        known = bool(row.get("known"))
        matched = int(row.get("matched") or 0)
        matched_project = row.get("matched_project") if matched > 0 else None
        return known, matched, (str(matched_project) if matched_project else None)

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        known, matched, _ = self.mark_structure_files_dirty_unknown_project_detail(
            paths, project, op, after_hash, mtime, source_client
        )
        return known, matched

    def _fetch_linked_entity_rows(self, episode_uuid: str) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher import non_derived_view_cypher

        return self._store.execute(
            f"""
            MATCH (a:Episodic)
            WHERE a.uuid = $episode_uuid
               OR EXISTS {{ (a)-[:ADMITTED_ON]->(:TurnEvidence {{turn_id: $episode_uuid}}) }}
            OPTIONAL MATCH (g:Episodic {{uuid: a.resolved_episode_uuid}})
            WITH collect(DISTINCT a) + collect(DISTINCT g) AS anchors
            UNWIND anchors AS e
            MATCH (e)-[]-(n:Entity)
            WHERE {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={"episode_uuid": episode_uuid},
        )
