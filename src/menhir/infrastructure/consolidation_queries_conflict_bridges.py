"""Conflict listing and bridge-edge delegates.

Part of ConsolidationRepository; composed by menhir.infrastructure.consolidation_queries.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from menhir.domain.namespace import (
    edge_create_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.consolidation_queries_conflict_status import (
    _active_conflict_member_cypher,
)
from menhir.infrastructure.consolidation_queries_core import (
    MAX_BRIDGE_NEIGHBOURS,
    _bridge_neighbour_filter_cypher,
    automatic_lifecycle_protection_cypher,
    bridge_cypher,
)


class ConflictBridgesMixin:
    """Conflict listing and bridge-edge delegates."""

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
        """Return grouped conflicts keyed by conflict_group_id.

        ``include_all_members`` (opt-in, #654) selects groups that have at least one member
        in ``status`` but returns every live member of each, with its own status. The
        per-member LLM review needs the whole group to compare a member against.

        When ``status`` is ``None`` all conflict statuses are included.

        ``namespace`` filters members to one silo. It is opt-in per the namespace
        contract: ``None``/empty does not filter, preserving today's behavior exactly.

        ``created_before`` (a cutoff datetime) and ``oldest_first`` (bool) are opt-in for
        the stale-auto-resolver (CF-120) only. When both are left at their defaults the
        emitted Cypher and params are byte-for-byte identical to the pre-CF-120 form, so
        the MCP/explorer callers keep their newest-first listing.

        The predicate is applied per MEMBER, not per group. Conflict groups are
        namespace-homogeneous by construction -- the only writer of
        ``conflict_group_id`` is ``set_conflict``, whose single caller
        (``lifecycle_consolidation.record_conflict_pair``) is fed by consolidation and by
        enrichment correlation, both of which search for pair candidates scoped to the
        node's namespace (``group_ids=namespace_to_group_ids(...)``), so a pair
        can only form inside one silo, and the group-merge branch of ``set_conflict``
        preserves that inductively. A member-level predicate is nonetheless the correct
        form: it is what makes a legacy group that predates that scoping return only the
        caller's own half rather than leaking the other silo's content.
        """
        safe_limit = max(1, min(limit, 200))
        ns = str(namespace).strip() if namespace is not None else ""
        params: dict[str, Any] = {
            "status": status,
            "limit": safe_limit,
            **tenant_scope_params(ns or None),
        }

        group_clause = ""
        if group_id is not None:
            params["group_id"] = group_id
            group_clause = "\n              AND n.conflict_group_id = $group_id"

        # Filtered POST-aggregation. A group's age is min(conflict_created_at) over its members,
        # so a member-level predicate would change what min() sees and could age a group by a
        # member the filter excluded. The trade is that the conflict_created_at index cannot
        # serve a post-aggregation filter; correctness of the age wins over the index here.
        cutoff_clause = ""
        if created_before is not None:
            params["created_before"] = created_before
            cutoff_clause = "\n            WHERE created_at < $created_before"

        # Both fragments below are constants chosen here, never caller text -- Cypher cannot
        # parameterize a sort direction, so this stays interpolation and stays a closed set.
        order = "ASC" if oldest_first else "DESC"

        if include_all_members:
            return self.neo4j.execute(
                f"""
                MATCH (n:Entity)
                WHERE n.conflict_group_id IS NOT NULL{group_clause}
                  AND ($status IS NULL OR n.conflict_status = $status)
                  AND {tenant_scope_cypher("n")}
                  AND {_active_conflict_member_cypher("n")}
                WITH n.conflict_group_id AS group_id,
                     min(n.conflict_created_at) AS created_at{cutoff_clause}
                WITH group_id, created_at
                ORDER BY created_at {order}
                LIMIT $limit
                MATCH (m:Entity)
                WHERE m.conflict_group_id = group_id
                  AND {tenant_scope_cypher("m")}
                  AND {_active_conflict_member_cypher("m")}
                WITH group_id, created_at, collect({{
                       uuid: m.uuid,
                       name: m.name,
                       content: coalesce(m.summary, m.content, ''),
                       status: m.conflict_status,
                       scope: m.scope,
                       node_created_at: m.created_at
                     }}) AS members
                RETURN group_id, created_at, members
                ORDER BY created_at {order}
                """,
                params=params,
            )

        return self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id IS NOT NULL{group_clause}
              AND ($status IS NULL OR n.conflict_status = $status)
              AND {tenant_scope_cypher("n")}
              AND {_active_conflict_member_cypher("n")}
            WITH n.conflict_group_id AS group_id,
                 min(n.conflict_created_at) AS created_at,
                 collect({{
                   uuid: n.uuid,
                   name: n.name,
                   content: coalesce(n.summary, n.content, ''),
                   status: n.conflict_status,
                   scope: n.scope,
                   node_created_at: n.created_at
                 }}) AS members{cutoff_clause}
            RETURN
              group_id,
              created_at,
              members
            ORDER BY created_at {order}
            LIMIT $limit
            """,
            params=params,
        )

    def list_conflict_pairs(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Compatibility wrapper for older callers.

        Returns grouped rows from ``list_conflict_groups``.
        """
        return self.list_conflict_groups(status=status, limit=limit)

    def bridge_edges_for_node(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> int:
        """Bridge edges around a single GONE node without deleting it.

        Called immediately after setting ``freshness = 'GONE'`` during manual
        conflict resolution so that the removed node's former neighbors are
        reconnected before the 24 h decay sweep runs.

        Bridges follow ``bridge_cypher`` (adjacency edges only; live, non-derived, same-tenant
        neighbours; none for a hub). When ``namespace`` is supplied, the node and its neighbors
        stay in that silo.
        """
        return self.bridge_edges_for_nodes([node_uuid], namespace=namespace)

    def bridge_edges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> int:
        """Bridge edges around multiple GONE nodes efficiently in one query.

        Called immediately after setting ``freshness = 'GONE'`` during manual
        conflict resolution so that the removed nodes' former neighbors are
        reconnected before the 24 h decay sweep runs.

        Bridges follow ``bridge_cypher``: adjacency edges only, live non-derived same-tenant
        neighbours that are not themselves being removed, one edge per pair, none for a hub. When
        ``namespace`` is supplied, all participants are restricted to that silo. Returns the number
        of edges created.
        """
        return int(self.bridge_edges_for_nodes_detailed(node_uuids, namespace=namespace)[
            "edges_bridged"
        ])

    def bridge_edges_for_nodes_detailed(
        self, node_uuids: list[str], *, namespace: str | None = None, tx: Any | None = None
    ) -> dict[str, Any]:
        """``bridge_edges_for_nodes`` plus the removed nodes skipped as hubs.

        With ``tx`` the statement runs in that open transaction instead of its own. Returns ``{"edges_bridged": int, "bridge_skipped_hubs": [uuid, ...]}``.
        """
        node_uuids = list(dict.fromkeys(node_uuids))
        if not node_uuids:
            return {"edges_bridged": 0, "bridge_skipped_hubs": []}

        scope_params = edge_create_scope_params(namespace)
        bridge = bridge_cypher(
            excluded="$node_uuids",
            neighbor_filters=(tenant_scope_cypher("neighbor"),),
            pair_filters=(tenant_scope_cypher("a"), tenant_scope_cypher("b")),
            has_write_scope=bool(scope_params["edge_write_namespaces"]),
        )
        query = f"""
            UNWIND $node_uuids AS node_uuid
            MATCH (n:Entity {{uuid: node_uuid}})
            WHERE n.freshness = 'GONE'
              AND {tenant_scope_cypher("n")}
              AND {automatic_lifecycle_protection_cypher("n")}
            {bridge}
            RETURN sum(coalesce(edges_bridged, 0)) AS total_edges_bridged,
                   collect(CASE WHEN bridge_skipped THEN node_uuid END) AS skipped_hubs
            """
        bridge_params = {"node_uuids": node_uuids, **tenant_scope_params(namespace), **scope_params}
        if tx is not None:
            rows = tx.execute(query, bridge_params)
        else:
            rows = self.neo4j.execute(query, params=bridge_params)
        if not rows:
            return {"edges_bridged": 0, "bridge_skipped_hubs": []}
        return {
            "edges_bridged": int(rows[0].get("total_edges_bridged", 0) or 0),
            "bridge_skipped_hubs": [str(u) for u in (rows[0].get("skipped_hubs") or [])],
        }

    def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        """READ-ONLY upper bound on the bridges removing these nodes would create.

        Counts each node's eligible neighbours k with the same filters ``bridge_cypher`` uses.
        Returns ``{"neighbour_counts": {uuid: k}, "estimated_edges": sum k(k-1)/2 over nodes with
        k <= MAX_BRIDGE_NEIGHBOURS, "over_cap": [uuid, ...]}``. It is an upper bound: pairs that
        already have an edge, or that two removed nodes share, are not netted out.
        """
        node_uuids = list(dict.fromkeys(node_uuids))
        if not node_uuids:
            return {"neighbour_counts": {}, "estimated_edges": 0, "over_cap": []}
        where = _bridge_neighbour_filter_cypher(
            "n", "neighbor", "$node_uuids", (tenant_scope_cypher("neighbor"),)
        )
        rows = self.neo4j.execute(
            f"""
            UNWIND $node_uuids AS node_uuid
            MATCH (n:Entity {{uuid: node_uuid}})
            WHERE {tenant_scope_cypher("n")}
            OPTIONAL MATCH (n)-[:{adjacency_edge_pattern()}]-(neighbor:Entity)
            WHERE {where}
            RETURN n.uuid AS uuid, count(DISTINCT neighbor) AS k
            """,
            params={"node_uuids": node_uuids, **tenant_scope_params(namespace)},
        )
        counts = {str(r["uuid"]): int(r.get("k", 0) or 0) for r in rows}
        over = sorted(u for u, k in counts.items() if k > MAX_BRIDGE_NEIGHBOURS)
        estimated = sum(k * (k - 1) // 2 for k in counts.values() if k <= MAX_BRIDGE_NEIGHBOURS)
        return {"neighbour_counts": counts, "estimated_edges": estimated, "over_cap": over}
