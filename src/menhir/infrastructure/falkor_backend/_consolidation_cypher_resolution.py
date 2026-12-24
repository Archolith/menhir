"""Conflict requeue/listing and bridge estimation.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    episode_erasure_lookup_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend._consolidation_cypher_gates import (
    _bridge_neighbor_read, _eligible_bridge_neighbors_falkor, _create_bridges_for_removed_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _erasure_marker_optional,
    _reTAINING_view_optional,
)

def requeue_conflicts_for_llm_review_falkor(
    repo: Any,
    *,
    from_status: str = "unresolved",
    limit: int = 200,
    namespace: str | None = None,
) -> int:
    safe_limit = max(1, min(limit, 1000))
    ns = str(namespace).strip() if namespace is not None else ""
    tparams = tenant_scope_params(ns or None)
    gid_rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id IS NOT NULL
          AND n.conflict_status = $from_status
          AND {tenant_scope_cypher("n")}
          AND {non_derived_view_cypher("n")}
        WITH n, (NOT {memory_retired_cypher("n", native=True)}) AS _n_active
        WHERE _n_active
        {_reTAINING_view_optional("n")}
        {_erasure_marker_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
        WHERE _rv_cnt = 0 AND _em_cnt = 0
        RETURN DISTINCT n.conflict_group_id AS gid
        LIMIT $limit
        """,
        params={"from_status": from_status, "limit": safe_limit, **tparams},
    )
    gids = [str(r["gid"]) for r in gid_rows if r.get("gid")]
    if not gids:
        return 0
    rows = repo.execute(
        f"""
        MATCH (m:Entity)
        WHERE m.conflict_group_id IN $gids
          AND {tenant_scope_cypher("m")}
          AND {non_derived_view_cypher("m")}
        WITH m, (NOT {memory_retired_cypher("m", native=True)}) AS _m_active
        WHERE _m_active
        {_reTAINING_view_optional("m")}
        {_erasure_marker_optional("m")}
        WITH m, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
        WHERE _rv_cnt = 0 AND _em_cnt = 0
        SET m.conflict_pending_since = CASE WHEN m.conflict_status = 'pending_llm_review'
                                            THEN m.conflict_pending_since ELSE $now END,
            m.conflict_status = 'pending_llm_review'
        RETURN count(DISTINCT m.conflict_group_id) AS groups_requeued
        """,
        params={"gids": gids, "now": falkor_now(), **tparams},
    )
    return int(rows[0].get("groups_requeued", 0)) if rows else 0


def list_conflict_groups_falkor(
    repo: Any,
    *,
    status: str | None = "unresolved",
    limit: int = 25,
    namespace: str | None = None,
    created_before: datetime | None = None,
    oldest_first: bool = False,
    include_all_members: bool = False,
    group_id: str | None = None,
) -> list[dict[str, Any]]:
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
    cutoff_clause = ""
    if created_before is not None:
        params["created_before"] = encode_instant(created_before)
        cutoff_clause = "\nWHERE created_at < $created_before"
    order = "ASC" if oldest_first else "DESC"

    # Active namespace erases withhold text. Without a group_id the fenced members are
    # dropped before aggregation; a group_id lookup keeps them with text blanked.
    if group_id is None:
        group_selection_gate = row_erasure_gate_cypher("n", "n")
        member_gate = row_erasure_gate_cypher("m", "m")
        member_name = "m.name"
        member_content = "coalesce(m.summary, m.content, '')"
        listing_gate = row_erasure_gate_cypher("n", "n")
        listing_name = "n.name"
        listing_content = "coalesce(n.summary, n.content, '')"
    else:
        group_selection_gate = ""
        member_gate = (
            f"{episode_erasure_lookup_cypher('m')}"
            "WITH DISTINCT m, (_episode_fence IS NULL) AS text_ok\n"
        )
        member_name = "CASE WHEN text_ok THEN m.name ELSE null END"
        member_content = (
            "CASE WHEN text_ok THEN coalesce(m.summary, m.content, '') ELSE null END"
        )
        listing_gate = (
            f"{episode_erasure_lookup_cypher('n')}"
            "WITH DISTINCT n, (_episode_fence IS NULL) AS text_ok\n"
        )
        listing_name = "CASE WHEN text_ok THEN n.name ELSE null END"
        listing_content = (
            "CASE WHEN text_ok THEN coalesce(n.summary, n.content, '') ELSE null END"
        )

    if include_all_members:
        group_rows = repo.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id IS NOT NULL{group_clause}
              AND ($status IS NULL OR n.conflict_status = $status)
              AND {tenant_scope_cypher("n")}
              AND {non_derived_view_cypher("n")}
            WITH n, (NOT {memory_retired_cypher("n", native=True)}) AS _n_active
            WHERE _n_active
            {_reTAINING_view_optional("n")}
            {_erasure_marker_optional("n")}
            WITH n, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
            WHERE _rv_cnt = 0 AND _em_cnt = 0
            {group_selection_gate}
            WITH n.conflict_group_id AS group_id,
                 min(n.conflict_created_at) AS created_at{cutoff_clause}
            RETURN group_id, created_at
            ORDER BY created_at {order}
            LIMIT $limit
            """,
            params=params,
        )
        if not group_rows:
            return []
        gids = [r["group_id"] for r in group_rows]
        created_by_gid = {r["group_id"]: r["created_at"] for r in group_rows}
        member_rows = repo.execute(
            f"""
            MATCH (m:Entity)
            WHERE m.conflict_group_id IN $gids
              AND {tenant_scope_cypher("m")}
              AND {non_derived_view_cypher("m")}
            WITH m, (NOT {memory_retired_cypher("m", native=True)}) AS _m_active
            WHERE _m_active
            {_reTAINING_view_optional("m")}
            {_erasure_marker_optional("m")}
            WITH m, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
            WHERE _rv_cnt = 0 AND _em_cnt = 0
            {member_gate}
            RETURN m.conflict_group_id AS group_id,
                   collect({{
                       uuid: m.uuid,
                       name: {member_name},
                       content: {member_content},
                       status: m.conflict_status,
                       scope: m.scope,
                       node_created_at: m.created_at
                   }}) AS members
            """,
            params={"gids": gids, **tenant_scope_params(ns or None)},
        )
        members_by_gid = {r["group_id"]: r["members"] for r in member_rows}
        return [
            {
                "group_id": gid,
                "created_at": created_by_gid[gid],
                "members": members_by_gid[gid],
            }
            for gid in gids
            if members_by_gid.get(gid)
        ]

    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id IS NOT NULL{group_clause}
          AND ($status IS NULL OR n.conflict_status = $status)
          AND {tenant_scope_cypher("n")}
          AND {non_derived_view_cypher("n")}
        WITH n, (NOT {memory_retired_cypher("n", native=True)}) AS _n_active
        WHERE _n_active
        {_reTAINING_view_optional("n")}
        {_erasure_marker_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
        WHERE _rv_cnt = 0 AND _em_cnt = 0
        {listing_gate}
        WITH n.conflict_group_id AS group_id,
             min(n.conflict_created_at) AS created_at,
             collect({{
                 uuid: n.uuid,
                 name: {listing_name},
                 content: {listing_content},
                 status: n.conflict_status,
                 scope: n.scope,
                 node_created_at: n.created_at
             }}) AS members{cutoff_clause}
        RETURN group_id, created_at, members
        ORDER BY created_at {order}
        LIMIT $limit
        """,
        params=params,
    )


def bridge_edges_for_nodes_detailed_falkor(
    repo: Any,
    node_uuids: list[str],
    *,
    max_bridge_neighbours: int,
    namespace: str | None = None,
) -> dict[str, Any]:
    total = 0
    skipped: list[str] = []
    tparams = tenant_scope_params(namespace)
    for uid in node_uuids:
        eligible = repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $u}})
            WHERE n.freshness = 'GONE'
              AND {tenant_scope_cypher("n")}
              AND {non_derived_view_cypher("n")}
            {_reTAINING_view_optional("n")}
            WITH n, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            RETURN n.uuid AS uuid
            """,
            params={"u": uid, **tparams},
        )
        if not eligible:
            continue
        neighbors = _eligible_bridge_neighbors_falkor(
            repo,
            uid,
            node_uuids,
            max_bridge_neighbours=max_bridge_neighbours,
            namespace=namespace,
        )
        cnt, _uuids, hub = _create_bridges_for_removed_falkor(
            repo, uid, neighbors, max_bridge_neighbours=max_bridge_neighbours, write_namespace=namespace,
        )
        total += cnt
        if hub:
            skipped.append(uid)
    return {"edges_bridged": total, "bridge_skipped_hubs": skipped}


def estimate_bridges_for_nodes_falkor(
    repo: Any,
    node_uuids: list[str],
    *,
    max_bridge_neighbours: int,
    namespace: str | None = None,
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    tparams = tenant_scope_params(namespace)
    for uid in node_uuids:
        rows = repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $u}})
            WHERE {tenant_scope_cypher("n")}
            {_bridge_neighbor_read(scoped=True)}
            RETURN n.uuid AS uuid, count(DISTINCT uuid) AS k
            """,
            params={"u": uid, "excluded": node_uuids, **tparams},
        )
        if rows:
            counts[str(rows[0]["uuid"])] = int(rows[0].get("k", 0) or 0)
    over = sorted(u for u, k in counts.items() if k > max_bridge_neighbours)
    estimated = sum(k * (k - 1) // 2 for k in counts.values() if k <= max_bridge_neighbours)
    return {"neighbour_counts": counts, "estimated_edges": estimated, "over_cap": over}
