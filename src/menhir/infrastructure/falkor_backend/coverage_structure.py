"""Graphiti coverage reads and structural anchoring/dirty marking.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import Any

class CoverageStructureMixin:
    """Graphiti coverage reads and structural anchoring/dirty marking."""

    def read_graphiti_coverage(
        self,
        namespaces: list[str],
        *,
        declared_version: str,
    ) -> Any:
        from menhir.domain.episode_nodes import menhir_queue_episode_cypher
        from menhir.domain.graphiti_coverage_receipt import coverage_outcome_cypher
        from menhir.domain.ingest_manifest import Coverage, Outcome
        from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
        from menhir.infrastructure.erasure_fence import fence_key_cypher

        fence_query = """
            UNWIND $namespaces AS namespace
            OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
            RETURN namespace, coalesce(size(f.erasing_ops), 0) > 0 AS erasure_active
            """
        before = self._store.execute(fence_query, params={"namespaces": namespaces})
        if any(row.get("erasure_active") for row in before):
            return None
        scan_rows = self._store.execute(
            f"""
            MATCH (n:Episodic)
            WHERE {menhir_queue_episode_cypher()}
              AND n.uuid IS NOT NULL
              AND n.processing_state IS NOT NULL
              AND {EPISODE_NOT_ERASED}
            OPTIONAL MATCH (_em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH n, _em, {fence_key_cypher("n")} AS namespace
            WHERE _em IS NULL AND namespace IN $namespaces
            WITH {coverage_outcome_cypher("n", native_instant=True)} AS outcome
            RETURN outcome, count(*) AS units
            """,
            params={
                "namespaces": namespaces,
                "graphiti_declared_version": declared_version,
            },
            timeout_s=60.0,
        )
        after = self._store.execute(fence_query, params={"namespaces": namespaces})
        if any(row.get("erasure_active") for row in after):
            return None
        outcomes: dict[Outcome, int] = {}
        for row in scan_rows:
            outcome = row.get("outcome")
            if outcome is not None:
                outcomes[outcome] = outcomes.get(outcome, 0) + int(row.get("units") or 0)
        return Coverage(
            unit="episode",
            expected=sum(outcomes.values()),
            outcomes=outcomes,
            basis="observed_snapshot",
        )

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.falkor_backend.misc import (
            resolve_structural_entities_falkor,
        )

        return resolve_structural_entities_falkor(
            self._store, project, file_paths, limit=limit
        )

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.falkor_backend.misc import create_anchor_edges_falkor

        return create_anchor_edges_falkor(
            self._store,
            memory_uuid,
            structural_uuids,
            confidence=confidence,
            source=source,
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
        from menhir.infrastructure.falkor_backend.queries import (
            mark_structure_files_dirty_falkor_detail,
        )

        return mark_structure_files_dirty_falkor_detail(
            self._store, paths, project, op, after_hash, mtime, source_client
        )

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
        from menhir.infrastructure.falkor_backend.queries import (
            mark_structure_files_dirty_unknown_project_falkor_detail,
        )

        return mark_structure_files_dirty_unknown_project_falkor_detail(
            self._store, paths, project, op, after_hash, mtime, source_client
        )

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
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            fetch_linked_entities_for_episode_falkor,
        )

        return fetch_linked_entities_for_episode_falkor(self._store, episode_uuid)
