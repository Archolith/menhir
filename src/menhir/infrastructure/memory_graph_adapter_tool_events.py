"""Hook Center tool/file-event delegates and structural anchoring delegates.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


class ToolEventsMixin:
    """Hook Center tool/file-event delegates and structural anchoring delegates."""

    # --- Hook Center tool/file events (v0): deterministic dirty/stale marking ---
    def record_file_event(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.record_file_event(**kwargs)

    def list_dirty_files(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.list_dirty_files(**kwargs)

    def stale_anchored_memories(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.stale_anchored_memories(**kwargs)

    def clear_file_dirty(self, **kwargs: Any) -> int:
        return self._tool_events.clear_file_dirty(**kwargs)

    def tool_event_dirty_stats(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.dirty_stats(**kwargs)

    def record_stale_anchor_verification(self, **kwargs: Any) -> dict[str, Any]:
        return self._tool_events.record_stale_anchor_verification(**kwargs)

    def list_stale_anchor_verifications(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._tool_events.list_stale_anchor_verifications(**kwargs)

    def latest_stale_anchor_verifications(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
        return self._tool_events.latest_stale_anchor_verifications(**kwargs)

    # -------------------------------------------------------------------------
    # Structural anchoring delegates
    # -------------------------------------------------------------------------

    def anchor_semantic_to_structural(
        self,
        semantic_uuids: list[str],
        candidate_paths: list[str],
        *,
        anchor_source: str = "narrative_path",
        weight: float = 1.0,
        project_filter: str | list[str] | None = None,
        max_edges: int,
        executor: object | None = None,
    ) -> int:
        """Resolve file paths and create ANCHORED_TO edges from semantic entities."""
        # executor is accepted for call-site fencing; the underlying structural writes do not
        # yet accept an executor, so it is not forwarded. graph_writes/falkor are intentionally
        # not edited here; resolve_structural_entities/create_anchor_edges need executor plumbing.
        resolved = self._backend.resolve_structural_entities(
            project_filter, candidate_paths, limit=None
        )
        if not resolved:
            return 0
        structural_uuids = [r["uuid"] for r in resolved]
        return self._backend.create_anchor_edges(
            semantic_uuids,
            structural_uuids,
            confidence=weight,
            source=anchor_source,
            max_edges=max_edges,
        )

    def find_cross_linked_semantic_entities(
        self, structural_uuids: list[str]
    ) -> list[str]:
        """Find semantic entity UUIDs anchored to the given structural entities."""
        return self._backend.find_cross_linked_semantic_entities(structural_uuids)
