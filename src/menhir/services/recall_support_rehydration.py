"""Rehydration firing and file-context resolution.

Part of RecallSupportMixin; composed by menhir.services.recall_support.
"""

from __future__ import annotations

import asyncio
from time import perf_counter
from menhir.infrastructure.telemetry import record_mcp_event
from menhir.services.recall_support_core import logger

class RecallRehydrationMixin:
    """Rehydration firing and file-context resolution."""

    async def _fire_rehydration(
        self, node_uuid: str, *, source_node_uuid: str | None = None, namespace: str | None = None
    ) -> None:
        """Supervised background rehydration for a COMPRESSED node."""
        if self.lifecycle_service is None:
            return

        started = perf_counter()
        try:
            rehydrated = await self.lifecycle_service.rehydrate_node(
                node_uuid,
                new_context=None,
                source_node_uuid=source_node_uuid,
                **({"namespace": namespace} if namespace is not None else {}),
            )
            duration_ms = int((perf_counter() - started) * 1000)
            record_mcp_event(
                kind="background",
                operation="rehydration",
                payload={
                    "node_uuid": node_uuid,
                    "source_node_uuid": source_node_uuid,
                    "trigger": "retrieval",
                },
                result={"rehydrated": rehydrated},
                duration_ms=duration_ms,
                success=rehydrated,
            )
        except Exception:  # background task: log and record, never propagate
            duration_ms = int((perf_counter() - started) * 1000)
            logger.exception("Rehydration failed for node=%s", node_uuid)
            record_mcp_event(
                kind="background",
                operation="rehydration",
                payload={
                    "node_uuid": node_uuid,
                    "source_node_uuid": source_node_uuid,
                    "trigger": "retrieval",
                },
                result={"error": "rehydration_failed"},
                duration_ms=duration_ms,
                success=False,
            )

    async def _normalize_file_context_path(self, file_path: str, project: str | None = None) -> str:
        """Use the file resolver's repo-relative spelling for StructureOracle overlap."""
        from menhir.domain.structure_paths import is_absolute_spelling
        from menhir.infrastructure.structural_anchoring import resolve_file_reference

        projects = []
        if is_absolute_spelling(file_path):
            list_projects = getattr(self.graph_adapter, "list_structure_projects", None)
            if callable(list_projects):
                try:
                    projects = await asyncio.to_thread(list_projects) or []
                except Exception:
                    logger.debug("Failed to list structure projects for file context", exc_info=True)
        reference = resolve_file_reference(file_path, projects, project)
        return reference[1].removeprefix("./") if reference else ""

    async def _resolve_file_context_with_project(
        self,
        file_path: str,
        project: str | None = None,
        *, namespace: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Resolve file path -> structural neighbors -> (semantic UUIDs, resolved project).

        Returns semantic entity UUIDs that are ANCHORED_TO structural entities
        in the file's neighborhood alongside the resolved structure project (if any),
        so downstream scope wardens receive the inferred project even when the caller
        omitted ``file_context_project`` (S3.4.2 F04).
        """
        from menhir.infrastructure.structural_anchoring import resolve_file_reference

        projects = await asyncio.to_thread(self.graph_adapter.list_structure_projects)
        reference = resolve_file_reference(file_path, projects, project)
        if reference is None:
            return [], project
        project, normalized = reference

        if not project:
            project_names = [p["name"] for p in projects if p.get("name")]
            if not project_names:
                return [], None
            bulk_result = await asyncio.to_thread(
                self.graph_adapter._structure.resolve_structural_neighbors_bulk,
                project_names, normalized,
            )
            if bulk_result:
                project, structural_neighbors = bulk_result
            else:
                return [], None
        else:
            structural_neighbors = await asyncio.to_thread(
                self.graph_adapter._structure.resolve_structural_neighbors,
                project, normalized,
            )

        resolved_project = project or None
        if not structural_neighbors:
            return [], resolved_project

        uuids = await asyncio.to_thread(
            self.graph_adapter.find_cross_linked_semantic_entities, structural_neighbors,
            **({"namespace": namespace} if namespace is not None else {}),
        )
        return uuids, resolved_project

    async def _resolve_file_context(
        self,
        file_path: str,
        project: str | None = None,
        *, namespace: str | None = None,
    ) -> list[str]:
        """Resolve file path -> structural neighbors -> cross-linked semantic UUIDs."""
        uuids, _ = await self._resolve_file_context_with_project(
            file_path, project, namespace=namespace,
        )
        return uuids
