"""Self-contained FalkorDBLite implementation of ConsolidationRepository."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.base.graph_writes import write_edge_facts
from menhir.infrastructure.falkor_backend._consolidation_cypher import (
    auto_resolve_settled_conflict_group_falkor,
    bridge_and_delete_falkor,
    bridge_edges_for_nodes_detailed_falkor,
    complete_rehydration_falkor,
    compress_node_falkor,
    decay_delete_gate_passes_falkor,
    delete_entities_returning_uuids_falkor,
    delete_session_nodes_falkor,
    estimate_bridges_for_nodes_falkor,
    fetch_decay_candidates_falkor,
    fetch_rehydration_state_falkor,
    fetch_session_entities_falkor,
    fetch_ttl_expired_session_uuids_falkor,
    increment_edge_weight_falkor,
    increment_edge_weights_falkor,
    list_conflict_groups_falkor,
    mark_decay_candidates_selected_falkor,
    newly_unreferenced_evidence_falkor,
    promote_to_persistent_falkor,
    remove_conflict_member_falkor,
    requeue_conflicts_for_llm_review_falkor,
    resolve_conflict_group_falkor,
    set_conflict_falkor,
    set_conflict_group_status_falkor,
    set_conflict_member_status_falkor,
    set_demote_ttl_falkor,
    update_sharpness_falkor,
)
from menhir.infrastructure.publish_fence import ClaimFence, CopyFenced, GateFence

MAX_BRIDGE_NEIGHBOURS = 20


class FalkorConflictResolveRefused(ValueError):
    """Conflict resolve refused as a whole on FalkorDBLite."""

    def __init__(self, reason: str, detail: str = "") -> None:
        suffix = f": {detail}" if detail else ""
        super().__init__(f"Conflict resolve refused ({reason}){suffix}. Nothing was changed.")
        self.reason = reason


def _summary_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _overlap_ratio(left: str | None, right: str | None) -> float:
    lt = set(re.findall(r"[A-Za-z0-9_]+", (left or "").lower()))
    rt = set(re.findall(r"[A-Za-z0-9_]+", (right or "").lower()))
    if not lt and not rt:
        return 1.0
    union = lt | rt
    return len(lt & rt) / len(union) if union else 0.0


@graph_operations("consolidation")
class FalkorConsolidationRepository:
    """Self-contained FalkorDBLite implementation of ConsolidationRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def sync_edge_counts(self) -> int:
        rows = self._repo.execute(
            """
            MATCH (n:Entity)
            OPTIONAL MATCH (n)-[r]-()
            WHERE r IS NULL OR type(r) <> 'ANCHORED_TO'
            WITH n, count(DISTINCT r) AS edge_count
            SET n.edge_count = edge_count
            RETURN count(n) AS synced
            """
        )
        return int(rows[0].get("synced", 0) or 0) if rows else 0

    def increment_edge_weight(self, edge_uuid: str) -> bool:
        return increment_edge_weight_falkor(self._repo, edge_uuid)

    def increment_edge_weights(self, edge_uuids: list[str], *, namespace: str | None = None) -> int:
        if not edge_uuids:
            return 0
        return increment_edge_weights_falkor(self._repo, edge_uuids, namespace=namespace)

    def update_edge_facts(
        self,
        updates: list[dict[str, str]],
        *,
        claim: ClaimFence | None = None,
        gate: GateFence | None = None,
    ) -> int:
        return write_edge_facts(self._repo, updates, claim=claim, gate=gate)

    def fetch_node_freshness(self, node_uuids: list[str]) -> dict[str, str]:
        if not node_uuids:
            return {}
        rows = self._repo.execute(
            """
            MATCH (n:Entity)
            WHERE n.uuid IN $uuids
            RETURN n.uuid AS uuid, coalesce(n.freshness, 'ACTIVE') AS freshness
            """,
            params={"uuids": list(dict.fromkeys(node_uuids))},
        )
        return {
            str(r["uuid"]): str(r.get("freshness") or "ACTIVE")
            for r in rows
            if r.get("uuid")
        }

    def count_persistent_edges(self, node_uuid: str) -> int:
        rows = self._repo.execute(
            """
            MATCH (n:Entity {uuid: $node_uuid})-[r]-(other:Entity)
            WHERE other.scope IN ['PERSISTENT', 'PROMOTED']
              AND type(r) <> 'ANCHORED_TO'
              AND other.structure_role IS NULL
              AND coalesce(other.freshness, '') <> 'GONE'
            RETURN count(DISTINCT other) AS persistent_neighbors
            """,
            params={"node_uuid": node_uuid},
        )
        return int(rows[0].get("persistent_neighbors", 0) or 0) if rows else 0

    def list_conflict_pairs(
        self, *, status: str | None = "unresolved", limit: int = 25
    ) -> list[dict[str, Any]]:
        return self.list_conflict_groups(status=status, limit=limit)

    def bridge_edges_for_node(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> int:
        return self.bridge_edges_for_nodes([node_uuid], namespace=namespace)

    def bridge_edges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> int:
        return int(
            self.bridge_edges_for_nodes_detailed(node_uuids, namespace=namespace)[
                "edges_bridged"
            ]
        )

    def fetch_decay_candidates(
        self,
        freshness: str,
        *,
        min_days_since_accessed: float,
        max_edge_count: int,
        max_sharpness: float | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        return fetch_decay_candidates_falkor(
            self._repo,
            freshness,
            min_days_since_accessed=min_days_since_accessed,
            max_edge_count=max_edge_count,
            max_sharpness=max_sharpness,
            limit=limit,
        )

    def mark_decay_candidates_selected(self, node_uuids: list[str]) -> int:
        if not node_uuids:
            return 0
        return mark_decay_candidates_selected_falkor(self._repo, node_uuids)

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
        try:
            rows = compress_node_falkor(
                self._repo,
                node_uuid,
                compressed_summary,
                summary_sha=_summary_sha256(compressed_summary),
                read_content=read_content,
                min_days_since_accessed=min_days_since_accessed,
                read_summary=read_summary,
                read_epoch=read_epoch,
                fence_key=fence_key,
            )
        except CopyFenced:
            return False
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def fetch_rehydration_state(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, object]:
        return fetch_rehydration_state_falkor(self._repo, node_uuid, namespace=namespace)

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
        try:
            rows = complete_rehydration_falkor(
                self._repo,
                node_uuid,
                updated_content,
                read_summary=read_summary,
                read_base=read_base,
                source_uuids=source_uuids,
                read_epoch=read_epoch,
                namespace=namespace,
            )
        except CopyFenced:
            return False
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def bridge_and_delete(self, node_uuid: str, **kwargs: Any) -> dict[str, Any]:
        return bridge_and_delete_falkor(
            self._repo, node_uuid, max_bridge_neighbours=MAX_BRIDGE_NEIGHBOURS, **kwargs
        )

    def decay_delete_gate_passes(self, node_uuid: str, **kwargs: Any) -> bool:
        return decay_delete_gate_passes_falkor(
            self._repo, node_uuid, max_bridge_neighbours=MAX_BRIDGE_NEIGHBOURS, **kwargs
        )

    def update_sharpness(self, node_uuid: str, sharpness: float) -> bool:
        return update_sharpness_falkor(self._repo, node_uuid, sharpness)

    def fetch_session_entities(
        self,
        session_id: str | None = None,
        max_age_hours: float = 0,
        *,
        leave_out_erasing: bool = False,
    ) -> list[dict[str, Any]]:
        return fetch_session_entities_falkor(
            self._repo,
            session_id=session_id,
            max_age_hours=max_age_hours,
            leave_out_erasing=leave_out_erasing,
        )

    def promote_to_persistent(self, node_uuids: list[str]) -> list[str]:
        if not node_uuids:
            return []
        return promote_to_persistent_falkor(self._repo, node_uuids)

    def delete_session_nodes(self, node_uuids: list[str]) -> int:
        if not node_uuids:
            return 0
        return delete_session_nodes_falkor(self._repo, node_uuids)

    def delete_entities_returning_uuids(
        self,
        node_uuids: list[str],
        *,
        require_scope: str | None = None,
        protect_retention: bool = False,
        require_expired_ttl: bool = False,
    ) -> list[str]:
        if not node_uuids:
            return []
        return delete_entities_returning_uuids_falkor(
            self._repo,
            node_uuids,
            require_scope=require_scope,
            protect_retention=protect_retention,
            require_expired_ttl=require_expired_ttl,
        )

    def newly_unreferenced_evidence(self, node_uuids: list[str]) -> list[str]:
        if not node_uuids:
            return []
        return newly_unreferenced_evidence_falkor(self._repo, node_uuids)

    def set_demote_ttl(self, node_uuids: list[str], ttl_days: int) -> list[str]:
        if not node_uuids:
            return []
        return set_demote_ttl_falkor(self._repo, node_uuids, ttl_days)

    def fetch_ttl_expired_session_uuids(
        self, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        return fetch_ttl_expired_session_uuids_falkor(self._repo, session_id=session_id)

    def set_conflict(
        self,
        node_uuid_a: str,
        node_uuid_b: str,
        new_group_id: str,
        *,
        initial_status: str = "pending_llm_review",
    ) -> tuple[str, int]:
        return set_conflict_falkor(
            self._repo, node_uuid_a, node_uuid_b, new_group_id, initial_status=initial_status
        )

    def set_conflict_group_status(self, group_id: str, status: str) -> int:
        return set_conflict_group_status_falkor(self._repo, group_id, status)

    def set_conflict_member_status(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        to_status: str,
        namespace: str | None = None,
    ) -> bool:
        return set_conflict_member_status_falkor(
            self._repo,
            group_id,
            node_uuid,
            from_status=from_status,
            to_status=to_status,
            namespace=namespace,
        )

    def remove_conflict_member(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        resolution_status: str = "false_positive",
        namespace: str | None = None,
        reviewed_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        return remove_conflict_member_falkor(
            self._repo,
            group_id,
            node_uuid,
            from_status=from_status,
            resolution_status=resolution_status,
            namespace=namespace,
            reviewed_uuids=reviewed_uuids,
        )

    def auto_resolve_settled_conflict_group(self, group_id: str) -> list[str]:
        return auto_resolve_settled_conflict_group_falkor(self._repo, group_id)

    def requeue_conflicts_for_llm_review(
        self,
        *,
        from_status: str = "unresolved",
        limit: int = 200,
        namespace: str | None = None,
    ) -> int:
        return requeue_conflicts_for_llm_review_falkor(
            self._repo, from_status=from_status, limit=limit, namespace=namespace
        )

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
        return list_conflict_groups_falkor(
            self._repo,
            status=status,
            limit=limit,
            namespace=namespace,
            created_before=created_before,
            oldest_first=oldest_first,
            include_all_members=include_all_members,
            group_id=group_id,
        )

    def bridge_edges_for_nodes_detailed(
        self, node_uuids: list[str], *, namespace: str | None = None, tx: Any | None = None
    ) -> dict[str, Any]:
        _ = tx
        node_uuids = list(dict.fromkeys(node_uuids))
        if not node_uuids:
            return {"edges_bridged": 0, "bridge_skipped_hubs": []}
        return bridge_edges_for_nodes_detailed_falkor(
            self._repo,
            node_uuids,
            max_bridge_neighbours=MAX_BRIDGE_NEIGHBOURS,
            namespace=namespace,
        )

    def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        node_uuids = list(dict.fromkeys(node_uuids))
        if not node_uuids:
            return {"neighbour_counts": {}, "estimated_edges": 0, "over_cap": []}
        return estimate_bridges_for_nodes_falkor(
            self._repo,
            node_uuids,
            max_bridge_neighbours=MAX_BRIDGE_NEIGHBOURS,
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
        return resolve_conflict_group_falkor(
            self._repo,
            conflict_group_id,
            action,
            keep_uuid=keep_uuid,
            remove_uuid=remove_uuid,
            resolution_status=resolution_status,
            allow_promoted_removal=allow_promoted_removal,
            namespace=namespace,
            max_bridge_neighbours=MAX_BRIDGE_NEIGHBOURS,
            summary_sha256_fn=_summary_sha256,
            overlap_fn=_overlap_ratio,
            refused_exc_cls=FalkorConflictResolveRefused,
        )
