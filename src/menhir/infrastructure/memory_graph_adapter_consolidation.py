"""Consolidation and decay delegates, memory overview/listing delegates, and session TTL.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class ConsolidationMixin:
    """Consolidation and decay delegates, memory overview/listing delegates, and session TTL."""

    # -------------------------------------------------------------------------
    # Consolidation delegates → ConsolidationRepository
    # -------------------------------------------------------------------------

    def fetch_decay_candidates(
        self,
        freshness: str,
        *,
        min_days_since_accessed: float,
        max_edge_count: int,
        max_sharpness: float | None = None,
    ) -> list[dict[str, object]]:
        return self._consolidation.fetch_decay_candidates(
            freshness,
            min_days_since_accessed=min_days_since_accessed,
            max_edge_count=max_edge_count,
            max_sharpness=max_sharpness,
        )

    def compress_node(
        self,
        node_uuid: str,
        compressed_summary: str,
        *,
        read_content: str | None,
        min_days_since_accessed: float,
        read_summary: str | None = None,
        read_epoch: int,
        fence_key: str | None = None,
    ) -> bool:
        return self._consolidation.compress_node(
            node_uuid, compressed_summary, read_content=read_content,
            min_days_since_accessed=min_days_since_accessed, read_summary=read_summary,
            read_epoch=read_epoch, fence_key=fence_key,
        )

    def mark_decay_candidates_selected(self, node_uuids: list[str]) -> int:
        return self._consolidation.mark_decay_candidates_selected(node_uuids)

    def fetch_node_freshness(self, node_uuids: list[str]) -> dict[str, str]:
        return self._consolidation.fetch_node_freshness(node_uuids)

    def fetch_rehydration_state(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, object]:
        return self._consolidation.fetch_rehydration_state(node_uuid, namespace=namespace)

    def complete_rehydration(
        self,
        node_uuid: str,
        updated_content: str | None = None,
        *,
        read_summary: str | None,
        read_base: str | None,
        source_uuids: tuple[str, ...] = (),
        read_epoch: int,
        namespace: str | None = None,
    ) -> bool:
        return self._consolidation.complete_rehydration(
            node_uuid, updated_content, read_summary=read_summary, read_base=read_base,
            source_uuids=source_uuids, read_epoch=read_epoch, namespace=namespace,
        )

    def bridge_and_delete(self, node_uuid: str, **gate: Any) -> dict[str, Any]:
        """Delegate; every gate keyword of ``ConsolidationRepository.bridge_and_delete`` is required."""
        return self._consolidation.bridge_and_delete(node_uuid, **gate)

    def decay_delete_gate_passes(self, node_uuid: str, **gate: Any) -> bool:
        return self._consolidation.decay_delete_gate_passes(node_uuid, **gate)

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        """Return high-level graph counts, optionally scoped to one silo (CF-33)."""
        return self._memory_queries.fetch_memory_overview(namespace)

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the most recently accessed or created memory nodes."""
        return self._backend.fetch_recent_memories(limit, namespace=namespace)

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return explicitly flagged memory nodes for bootstrap context reads."""
        return self._backend.fetch_flagged_memories(
            limit, workspace=workspace, namespace=namespace
        )

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        """Return a deterministic version fingerprint for the flagged-memory set."""
        return self._backend.fetch_flagged_memory_bootstrap_version(
            workspace=workspace, namespace=namespace
        )

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        """Count the startup pins a bootstrap read selects, keyed by bootstrap scope."""
        return self._backend.fetch_flagged_pin_counts(
            workspace=workspace, namespace=namespace
        )

    def unflag_structural_nodes(self) -> int:
        """One-time cleanup: remove user_flagged from structural graph nodes."""
        return self._memory_queries.unflag_structural_nodes()

    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        """The ids whose text may still be served or sent on: present and under no erase.

        For a flow that reads text in one step and uses it in a later one. Takes entity, View,
        episode and typed-assertion ids. ``since`` is ``dict(namespace_erasure_epochs())`` from
        before the first read, or ``None`` when the caller holds no earlier text.
        """
        return self._backend.readable_ids(ids, since=since)

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Return a single memory node by UUID, optionally restricted to one namespace."""
        return self._backend.fetch_memory_by_uuid(
            node_uuid, namespace=namespace
        )

    def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """One page of a silo's erasable records of one kind (see MemoryQueryRepository)."""
        return self._memory_queries.list_namespace_records(
            namespace, kind=kind, limit=limit, after_id=after_id, source=source
        )

    def namespace_status(self, namespace: str, *, include_similar: bool) -> dict[str, Any]:
        """Whether a namespace holds any record, and stored spellings it may mean (#671)."""
        return self._memory_queries.namespace_status(namespace, include_similar=include_similar)

    def fetch_memories_by_scope(
        self, scope: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return memory nodes filtered by scope, optionally restricted to one namespace."""
        return self._memory_queries.fetch_memories_by_scope(
            scope, limit, namespace=namespace
        )

    def fetch_memories_by_type(
        self, memory_type: str, limit: int = 10, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return entity memories filtered by type, optionally restricted to one namespace."""
        return self._memory_queries.fetch_memories_by_type(
            memory_type, limit, namespace=namespace
        )

    def fetch_session_entities(
        self,
        session_id: str | None = None,
        max_age_hours: float = 0,
        *,
        leave_out_erasing: bool = False,
    ) -> list[dict[str, Any]]:
        return self._consolidation.fetch_session_entities(
            session_id, max_age_hours, leave_out_erasing=leave_out_erasing
        )

    def count_persistent_edges(self, node_uuid: str) -> int:
        return self._consolidation.count_persistent_edges(node_uuid)

    def promote_to_persistent(self, node_uuids: list[str]) -> list[str]:
        return self._consolidation.promote_to_persistent(node_uuids)

    def delete_session_nodes(self, node_uuids: list[str]) -> int:
        return self._consolidation.delete_session_nodes(node_uuids)

    def set_demote_ttl(self, node_uuids: list[str], ttl_days: int) -> list[str]:
        return self._consolidation.set_demote_ttl(node_uuids, ttl_days)

    def fetch_ttl_expired_session_uuids(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return self._consolidation.fetch_ttl_expired_session_uuids(session_id)

    def update_sharpness(self, node_uuid: str, sharpness: float) -> bool:
        return self._consolidation.update_sharpness(node_uuid, sharpness)

    def set_conflict(
        self,
        node_uuid_a: str,
        node_uuid_b: str,
        new_group_id: str,
        *,
        initial_status: str = "pending_llm_review",
    ) -> tuple[str, int]:
        return self._consolidation.set_conflict(
            node_uuid_a, node_uuid_b, new_group_id, initial_status=initial_status
        )

    def set_conflict_group_status(self, group_id: str, status: str) -> int:
        return self._consolidation.set_conflict_group_status(group_id, status)

    def set_conflict_member_status(
        self, group_id: str, node_uuid: str, *, from_status: str, to_status: str,
        namespace: str | None = None,
    ) -> bool:
        return self._consolidation.set_conflict_member_status(
            group_id, node_uuid, from_status=from_status, to_status=to_status, namespace=namespace
        )

    def auto_resolve_settled_conflict_group(self, group_id: str) -> list[str]:
        return self._consolidation.auto_resolve_settled_conflict_group(group_id)

    def remove_conflict_member(
        self, group_id: str, node_uuid: str, *, from_status: str,
        resolution_status: str = "false_positive", namespace: str | None = None,
        reviewed_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.remove_conflict_member(
            group_id, node_uuid, from_status=from_status,
            resolution_status=resolution_status, namespace=namespace,
            reviewed_uuids=reviewed_uuids,
        )

    def requeue_conflicts_for_llm_review(
        self, *, from_status: str = "unresolved", limit: int = 200,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.requeue_conflicts_for_llm_review(
            from_status=from_status, limit=limit, namespace=namespace
        )
