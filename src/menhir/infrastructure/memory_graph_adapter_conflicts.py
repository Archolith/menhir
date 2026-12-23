"""Conflict governance delegates: groups, pairs, bridges, and resolution.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


class ConflictGovernanceMixin:
    """Conflict governance delegates: groups, pairs, bridges, and resolution."""

    # -------------------------------------------------------------------------
    # Conflict governance delegates → ConsolidationRepository
    # -------------------------------------------------------------------------

    def list_conflict_groups(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
        namespace: str | None = None,
        created_before: datetime | None = None,
        oldest_first: bool = False,
        include_all_members: bool = False,
        group_id: str | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "status": status,
            "limit": limit,
            "namespace": namespace,
            "created_before": created_before,
            "oldest_first": oldest_first,
            "include_all_members": include_all_members,
        }
        if group_id is not None:
            kwargs["group_id"] = group_id
        return self._consolidation.list_conflict_groups(**kwargs)

    def list_conflict_pairs(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        return self._consolidation.list_conflict_pairs(status=status, limit=limit)

    def bridge_edges_for_node(
        self,
        node_uuid: str,
        *,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.bridge_edges_for_node(
            node_uuid,
            namespace=namespace,
        )

    def bridge_edges_for_nodes(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> int:
        return self._consolidation.bridge_edges_for_nodes(
            node_uuids,
            namespace=namespace,
        )

    def bridge_edges_for_nodes_detailed(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.bridge_edges_for_nodes_detailed(
            node_uuids,
            namespace=namespace,
        )

    def estimate_bridges_for_nodes(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.estimate_bridges_for_nodes(
            node_uuids,
            namespace=namespace,
        )

    def resolve_conflict_group(
        self,
        conflict_group_id: str,
        action: str,
        *,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        resolution_status: str = "resolved",
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self._consolidation.resolve_conflict_group(
            conflict_group_id,
            action,
            keep_uuid=keep_uuid,
            remove_uuid=remove_uuid,
            resolution_status=resolution_status,
            allow_promoted_removal=allow_promoted_removal,
            namespace=namespace,
        )
