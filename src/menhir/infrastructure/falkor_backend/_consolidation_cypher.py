"""Segregated FalkorDBLite queries for ConsolidationRepository."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import combinations
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import (
    RETENTION_SOURCE_RELATIONSHIP,
    canonical_tenant_cypher,
    destructive_retention_allowed_cypher,
    same_tenant_cypher,
)
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import (
    falkor_cutoff,
    falkor_future,
    falkor_now,
)
from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from menhir.infrastructure.publish_fence import CopyFenced, execute_copy_fenced


def _reTAINING_view_optional(var: str, rv: str = "_rv") -> str:
    return (
        f"OPTIONAL MATCH ({var})-[:MENTIONS]->({rv}:Entity) "
        f"WHERE coalesce({rv}.is_view, false) "
        f"AND coalesce({rv}.view_current, {rv}.qs_current, true) "
        f"AND NOT coalesce({rv}.retired, false)"
    )


def _harmful_allowed_scalar(var: str) -> str:
    return (
        f"{non_derived_view_cypher(var)} "
        f"AND {destructive_retention_allowed_cypher(var, native=True)} "
        f"AND NOT {memory_retired_cypher(var, native=True)}"
    )


def _today_iso() -> str:
    return datetime.now(UTC).date().isoformat()


def _normalize_dt(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return encode_instant(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        return encode_instant(dt)
    except ValueError:
        return raw


# ---- Edge weight & decay -------------------------------------------------------------------------

def increment_edge_weight_falkor(repo: Any, edge_uuid: str) -> bool:
    rows = repo.execute(
        f"""
        MATCH ()-[r:{adjacency_edge_pattern()}]->()
        WHERE r.uuid = $edge_uuid
        SET r.weight = CASE
                WHEN coalesce(toFloat(r.weight), 1.0) + 0.1 < 5.0
                THEN coalesce(toFloat(r.weight), 1.0) + 0.1
                ELSE 5.0
            END,
            r.last_traversed = $now
        RETURN count(r) AS edges_updated
        """,
        params={"edge_uuid": edge_uuid, "now": falkor_now()},
    )
    return bool(rows and int(rows[0].get("edges_updated", 0)) > 0)


def increment_edge_weights_falkor(repo: Any, edge_uuids: list[str]) -> int:
    rows = repo.execute(
        f"""
        MATCH ()-[r:{adjacency_edge_pattern()}]->()
        WHERE r.uuid IN $edge_uuids
        SET r.weight = CASE
                WHEN coalesce(toFloat(r.weight), 1.0) + 0.1 < 5.0
                THEN coalesce(toFloat(r.weight), 1.0) + 0.1
                ELSE 5.0
            END,
            r.last_traversed = $now
        RETURN count(r) AS edges_updated
        """,
        params={"edge_uuids": list(dict.fromkeys(edge_uuids)), "now": falkor_now()},
    )
    return int(rows[0].get("edges_updated", 0)) if rows else 0


def fetch_decay_candidates_falkor(
    repo: Any,
    freshness: str,
    *,
    min_days_since_accessed: float,
    max_edge_count: int,
    max_sharpness: float | None = None,
    limit: int = 500,
) -> list[dict[str, object]]:
    recency = memory_recency_cypher("n", native=True)
    sharpness_clause = (
        "AND n.sharpness IS NOT NULL AND toFloat(n.sharpness) < $max_sharpness"
        if max_sharpness is not None
        else ""
    )
    query = f"""
        MATCH (n:Entity)
        WHERE n.scope = 'PERSISTENT'
          AND n.freshness = $freshness
          AND {recency} IS NOT NULL AND {recency} < $cutoff
          AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count
          AND NOT coalesce(n.rederive_pending, false)
          {sharpness_clause}
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        WITH n, {fence_key_cypher("n")} AS fence_key,
             n.decay_last_selected_at AS selected_at,
             toString({recency}) AS recency
        OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: fence_key}})
        RETURN n.uuid AS uuid,
               recency AS recency,
               n.type AS type,
               n.name AS name,
               n.content AS content,
               n.summary AS summary,
               n.scope AS scope,
               n.sharpness AS sharpness,
               n.edge_count AS edge_count,
               n.freshness AS freshness,
               n.user_flagged AS user_flagged,
               n.last_accessed AS last_accessed,
               {canonical_tenant_cypher("n")} AS namespace,
               coalesce(toInteger(n.rehydration_count), 0) AS rehydration_count,
               CASE WHEN n.target_date IS NOT NULL AND n.target_date < $today
                    THEN true ELSE false END AS target_date_passed,
               n.created_at AS created_at,
               fence_key AS fence_key,
               coalesce(f.erasure_epoch, 0) AS fence_epoch
        ORDER BY selected_at IS NOT NULL ASC, selected_at ASC,
                 coalesce(n.created_at, n.last_accessed) ASC, n.uuid
        LIMIT $limit
    """
    params: dict[str, object] = {
        "freshness": freshness,
        "cutoff": falkor_cutoff(days=min_days_since_accessed),
        "today": _today_iso(),
        "max_edge_count": max_edge_count,
        "limit": limit,
    }
    if max_sharpness is not None:
        params["max_sharpness"] = max_sharpness
    return repo.execute(query, params=params)


def mark_decay_candidates_selected_falkor(repo: Any, node_uuids: list[str]) -> int:
    rows = repo.execute(
        """
        MATCH (n:Entity) WHERE n.uuid IN $uuids
        SET n.decay_last_selected_at = $now
        RETURN count(n) AS marked
        """,
        {"uuids": list(dict.fromkeys(node_uuids)), "now": falkor_now()},
    )
    return int(rows[0].get("marked", 0)) if rows else 0


def compress_node_falkor(
    repo: Any,
    node_uuid: str,
    compressed_summary: str,
    *,
    summary_sha: str,
    read_content: str | None,
    min_days_since_accessed: float,
    read_summary: str | None = None,
    read_epoch: int | None = None,
    fence_key: str | None = None,
) -> list[dict[str, Any]]:
    source_text = read_content or read_summary or None
    recency = memory_recency_cypher("n", native=True)
    query = f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _rv_cnt = 0 AND _harmful_ok
          AND n.scope = 'PERSISTENT' AND n.freshness = 'ACTIVE'
          AND NOT coalesce(n.rederive_pending, false)
          AND coalesce(n.content, '') = coalesce($read_content, '')
          AND (coalesce($read_content, '') <> ''
               OR coalesce(n.summary, '') = coalesce($read_summary, ''))
          AND {recency} IS NOT NULL AND {recency} < $cutoff
        SET n.original_content = $source_text,
            n.content = $compressed_summary,
            n.compressed_summary_sha256 = $summary_sha,
            n.freshness = 'COMPRESSED'
        RETURN count(n) AS updated
    """
    params = {
        "node_uuid": node_uuid,
        "compressed_summary": compressed_summary,
        "summary_sha": summary_sha,
        "read_content": read_content,
        "read_summary": read_summary,
        "source_text": source_text,
        "cutoff": falkor_cutoff(days=min_days_since_accessed),
    }
    return execute_copy_fenced(
        repo, fence_key, read_epoch, [node_uuid],
        lambda tx: tx.execute(query, params), key_from_uuid=node_uuid,
    )


def fetch_rehydration_state_falkor(repo: Any, node_uuid: str) -> dict[str, object]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        WITH n, {fence_key_cypher("n")} AS fence_key
        OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: fence_key}})
        RETURN CASE WHEN coalesce(n.rederive_pending, false) THEN null ELSE n.content END AS content,
               CASE WHEN coalesce(n.rederive_pending, false) THEN null
                    ELSE n.original_content END AS original_content,
               CASE WHEN coalesce(n.rederive_pending, false) THEN null
                    ELSE n.compressed_summary_sha256 END AS compressed_summary_sha256,
               coalesce(toInteger(n.rehydration_count), 0) AS rehydration_count,
               size(coalesce(n.absorbed_from, [])) AS absorbed_count,
               fence_key AS fence_key,
               coalesce(f.erasure_epoch, 0) AS fence_epoch
        """,
        params={"node_uuid": node_uuid},
    )
    if not rows:
        return {
            "content": None,
            "original_content": None,
            "compressed_summary_sha256": None,
            "rehydration_count": 0,
            "absorbed_count": 0,
            "fence_key": None,
            "fence_epoch": None,
        }
    return dict(rows[0])


def complete_rehydration_falkor(
    repo: Any,
    node_uuid: str,
    updated_content: str | None = None,
    *,
    read_summary: str | None,
    read_base: str | None,
    source_uuids: tuple[str, ...] = (),
    read_epoch: int | None = None,
) -> list[dict[str, Any]]:
    query = f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
          AND n.scope = 'PERSISTENT' AND n.freshness = 'COMPRESSED'
          AND {non_derived_view_cypher("n")}
          AND ($updated_content IS NULL OR (
                coalesce(n.content, '') = coalesce($read_summary, '')
                AND coalesce(n.original_content, '') = coalesce($read_base, '')
                AND NOT coalesce(n.rederive_pending, false)))
        SET n.content = coalesce($updated_content, n.content),
            n.freshness = 'ACTIVE',
            n.last_accessed = $now,
            n.rehydration_count = coalesce(toInteger(n.rehydration_count), 0) + 1
        RETURN count(n) AS updated
    """
    params: dict[str, object] = {
        "node_uuid": node_uuid,
        "read_summary": read_summary,
        "read_base": read_base,
        "updated_content": updated_content,
        "now": falkor_now(),
    }
    if updated_content is None:
        return repo.execute(query, params=params)
    sources = [node_uuid, *(u for u in source_uuids if u)]
    return execute_copy_fenced(
        repo, None, read_epoch, sources,
        lambda tx: tx.execute(query, params), key_from_uuid=node_uuid,
    )


def _check_decay_delete_gate_falkor(
    repo: Any,
    node_uuid: str,
    *,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> bool:
    recency = memory_recency_cypher("n", native=True)
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _rv_cnt = 0 AND _harmful_ok
          AND n.scope = 'PERSISTENT'
          AND n.freshness = 'COMPRESSED'
          AND NOT coalesce(n.rederive_pending, false)
          AND NOT coalesce(n.decay_exempt, false)
          AND coalesce(n.type, 'SEMANTIC') = $read_type
          AND ($requires_target_date = false
               OR (n.target_date IS NOT NULL AND n.target_date < $today))
          AND {recency} IS NOT NULL AND {recency} < $cutoff
          AND {recency} <= $read_recency
          AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count
          AND coalesce(toInteger(n.edge_count), 0) <= $read_edge_count
          AND n.sharpness IS NOT NULL AND toFloat(n.sharpness) < $max_sharpness
          AND toFloat(n.sharpness) <= $read_sharpness
        OPTIONAL MATCH (n)-[inc]-(peer)
        RETURN n.uuid AS uuid,
               collect(CASE WHEN inc IS NULL THEN null ELSE
                   type(inc) + '|' + CASE WHEN startNode(inc) = n THEN 'out' ELSE 'in' END
                   + '|' + coalesce(peer.uuid, peer.name, toString(id(peer)))
               END) AS raw_sigs
        """,
        params={
            "node_uuid": node_uuid,
            "read_type": read_type,
            "requires_target_date": requires_target_date,
            "today": _today_iso(),
            "cutoff": falkor_cutoff(days=min_days),
            "read_recency": _normalize_dt(read_recency) or read_recency,
            "max_edge_count": max_edge_count,
            "read_edge_count": read_edge_count,
            "max_sharpness": max_sharpness,
            "read_sharpness": read_sharpness,
        },
    )
    if not rows:
        return False
    sigs = [s for s in (rows[0].get("raw_sigs") or []) if s is not None]
    if len(sigs) != int(read_rel_count):
        return False
    sig_set = set(sigs)
    return all(s in sig_set for s in read_rel_signatures)


def _bridge_neighbor_read(*, scoped: bool, carry: str = "") -> str:
    namespace_clause = f"AND {tenant_scope_cypher('neighbor')}" if scoped else ""
    retired = memory_retired_cypher(
        "neighbor",
        native=True,
        mentioning_episodes="_bridge_episodes",
        source_retention_protected="_bridge_retained > 0",
    )
    return f"""
        OPTIONAL MATCH (n)-[:{adjacency_edge_pattern()}]-(neighbor:Entity)
        WHERE neighbor.structure_role IS NULL
          AND {non_derived_view_cypher("neighbor")}
          AND coalesce(neighbor.freshness, '') <> 'GONE'
          AND NOT coalesce(neighbor.rederive_pending, false)
          AND NOT (neighbor.uuid IN $excluded)
          AND {same_tenant_cypher("n", "neighbor")}
          {namespace_clause}
        OPTIONAL MATCH (_source:Episodic)-[:{RETENTION_SOURCE_RELATIONSHIP}]->(neighbor)
        WHERE coalesce(_source.user_flagged, false) AND {same_tenant_cypher("_source", "neighbor")}
        WITH {carry}n, neighbor, count(_source) AS _bridge_retained
        OPTIONAL MATCH (_episode:Episodic)-[:MENTIONS]->(neighbor)
        WITH {carry}n, neighbor, _bridge_retained, collect(_episode) AS _bridge_episodes
        WITH {carry}n, CASE WHEN neighbor IS NOT NULL AND NOT {retired} THEN neighbor.uuid END AS uuid
        ORDER BY uuid
    """


def _eligible_bridge_neighbors_falkor(
    repo: Any,
    removed_uuid: str,
    excluded_uuids: list[str],
    *,
    max_bridge_neighbours: int,
    namespace: str | None = None,
) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $removed_uuid}})
        {_bridge_neighbor_read(scoped=namespace is not None)}
        WITH uuid WHERE uuid IS NOT NULL
        RETURN DISTINCT uuid
        ORDER BY uuid
        LIMIT $cap_plus_one
        """,
        params={
            "removed_uuid": removed_uuid,
            "excluded": excluded_uuids,
            "cap_plus_one": max_bridge_neighbours + 1,
            **(tenant_scope_params(namespace) if namespace is not None else {}),
        },
    )
    return [str(r["uuid"]) for r in rows if r.get("uuid")]


def _create_bridges_for_removed_falkor(
    repo: Any,
    removed_uuid: str,
    neighbors: list[str],
    *,
    max_bridge_neighbours: int,
) -> tuple[int, list[str], bool]:
    if len(neighbors) > max_bridge_neighbours:
        return 0, [], True
    now = falkor_now()
    created_uuids: list[str] = []
    for i in range(len(neighbors)):
        for j in range(i + 1, len(neighbors)):
            a_uuid, b_uuid = neighbors[i], neighbors[j]
            existing = repo.execute(
                f"""
                MATCH (a:Entity {{uuid: $a}})-[r:{adjacency_edge_pattern()}]-(b:Entity {{uuid: $b}})
                RETURN count(r) AS c
                """,
                params={"a": a_uuid, "b": b_uuid},
            )
            if existing and int(existing[0].get("c") or 0) > 0:
                continue
            edge_uuid = uuid4().hex
            repo.execute(
                """
                MATCH (a:Entity {uuid: $a}), (b:Entity {uuid: $b})
                CREATE (a)-[r:RELATES_TO {
                    uuid: $edge_uuid,
                    type: 'bridged',
                    bridged_from: $removed_uuid,
                    weight: 1.0,
                    source: 'system-derived',
                    scope: 'PERSISTENT',
                    created_at: $now,
                    last_traversed: $now
                }]->(b)
                RETURN r.uuid AS uuid
                """,
                params={
                    "a": a_uuid,
                    "b": b_uuid,
                    "edge_uuid": edge_uuid,
                    "removed_uuid": removed_uuid,
                    "now": now,
                },
            )
            created_uuids.append(edge_uuid)
    return len(created_uuids), created_uuids, False


def bridge_and_delete_falkor(
    repo: Any,
    node_uuid: str,
    *,
    max_bridge_neighbours: int,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> dict[str, Any]:
    with repo.fence_locks.hold(f"decay:{node_uuid}"):
        if not _check_decay_delete_gate_falkor(
            repo,
            node_uuid,
            min_days=min_days,
            max_edge_count=max_edge_count,
            max_sharpness=max_sharpness,
            read_type=read_type,
            read_edge_count=read_edge_count,
            read_sharpness=read_sharpness,
            read_recency=read_recency,
            requires_target_date=requires_target_date,
            read_rel_count=read_rel_count,
            read_rel_signatures=read_rel_signatures,
        ):
            return {"edges_bridged": 0, "deleted": 0}
        neighbors = _eligible_bridge_neighbors_falkor(
            repo, node_uuid, [node_uuid], max_bridge_neighbours=max_bridge_neighbours
        )
        edges_bridged, bridge_uuids, bridge_skipped = _create_bridges_for_removed_falkor(
            repo, node_uuid, neighbors, max_bridge_neighbours=max_bridge_neighbours
        )
        if not bridge_skipped:
            repo.execute(
                "MATCH (n:Entity {uuid: $u}) DETACH DELETE n",
                params={"u": node_uuid},
            )
        result: dict[str, Any] = {
            "edges_bridged": edges_bridged,
            "deleted": 0 if bridge_skipped else 1,
            "bridge_uuids": bridge_uuids,
        }
        if bridge_skipped:
            result["bridge_skipped_hubs"] = [node_uuid]
            result["reason"] = "bridge_cap_exceeded"
        return result


def decay_delete_gate_passes_falkor(
    repo: Any,
    node_uuid: str,
    *,
    max_bridge_neighbours: int,
    min_days: float,
    max_edge_count: int,
    max_sharpness: float,
    read_type: str,
    read_edge_count: int,
    read_sharpness: float,
    read_recency: str,
    requires_target_date: bool,
    read_rel_count: int,
    read_rel_signatures: list[str],
) -> bool:
    if not _check_decay_delete_gate_falkor(
        repo,
        node_uuid,
        min_days=min_days,
        max_edge_count=max_edge_count,
        max_sharpness=max_sharpness,
        read_type=read_type,
        read_edge_count=read_edge_count,
        read_sharpness=read_sharpness,
        read_recency=read_recency,
        requires_target_date=requires_target_date,
        read_rel_count=read_rel_count,
        read_rel_signatures=read_rel_signatures,
    ):
        return False
    neighbors = _eligible_bridge_neighbors_falkor(
        repo, node_uuid, [node_uuid], max_bridge_neighbours=max_bridge_neighbours
    )
    return len(neighbors) <= max_bridge_neighbours


def update_sharpness_falkor(repo: Any, node_uuid: str, sharpness: float) -> bool:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        WHERE {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.sharpness = $sharpness
        RETURN count(n) AS updated
        """,
        params={"node_uuid": node_uuid, "sharpness": sharpness},
    )
    return bool(rows and int(rows[0].get("updated", 0)) > 0)


# ---- Session / scope management ------------------------------------------------------------------

def fetch_session_entities_falkor(
    repo: Any, *, session_id: str | None = None, max_age_hours: float = 0
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    clauses = ["n.scope = 'SESSION'", non_derived_view_cypher("n")]
    if session_id is not None:
        clauses.append("n.session_id = $session_id")
        params["session_id"] = session_id
    if max_age_hours > 0:
        clauses.append("n.created_at IS NOT NULL AND n.created_at < $cutoff")
        params["cutoff"] = falkor_cutoff(hours=max_age_hours)
    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE {" AND ".join(clauses)}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        RETURN n.uuid AS uuid,
               n.name AS name,
               n.content AS content,
               n.summary AS summary,
               n.type AS type,
               n.sharpness AS sharpness,
               n.user_flagged AS user_flagged,
               n.session_id AS session_id,
               {canonical_tenant_cypher("n")} AS namespace,
               n.created_at AS created_at,
               n.ttl_expires AS ttl_expires
        ORDER BY n.created_at ASC, n.uuid
        """,
        params=params,
    )


def promote_to_persistent_falkor(repo: Any, node_uuids: list[str]) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION'
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.scope = 'PERSISTENT',
            n.freshness = 'ACTIVE',
            n.promoted_at = $now,
            n.ttl_expires = null
        RETURN collect(n.uuid) AS promoted_uuids
        """,
        params={"uuids": node_uuids, "now": falkor_now()},
    )
    return [str(u) for u in (rows[0].get("promoted_uuids") or [])] if rows else []


def delete_session_nodes_falkor(repo: Any, node_uuids: list[str]) -> int:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION'
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        DETACH DELETE n
        RETURN count(n) AS deleted
        """,
        params={"uuids": node_uuids},
    )
    return int(rows[0].get("deleted", 0)) if rows else 0


def delete_entities_returning_uuids_falkor(
    repo: Any,
    node_uuids: list[str],
    *,
    require_scope: str | None = None,
    protect_retention: bool = False,
    require_expired_ttl: bool = False,
) -> list[str]:
    clauses = ["n.uuid IN $uuids"]
    params: dict[str, Any] = {"uuids": node_uuids}
    if require_scope:
        clauses.append("n.scope = $scope")
        params["scope"] = require_scope
    if require_expired_ttl:
        clauses.append("n.ttl_expires IS NOT NULL AND n.ttl_expires < $now")
        params["now"] = falkor_now()
    protection_expr = (
        _harmful_allowed_scalar("n") if protect_retention else non_derived_view_cypher("n")
    )
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE {" AND ".join(clauses)}
        WITH n, ({protection_expr}) AS _prot_ok
        WHERE _prot_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        WITH collect(n) AS doomed, collect(n.uuid) AS deleted_uuids
        FOREACH (d IN doomed | DETACH DELETE d)
        RETURN deleted_uuids
        """,
        params=params,
    )
    return [str(u) for u in (rows[0].get("deleted_uuids") or [])] if rows else []


def newly_unreferenced_evidence_falkor(repo: Any, node_uuids: list[str]) -> list[str]:
    rows = repo.execute(
        """
        MATCH (e:Evidence)<-[:SUPPORTED_BY]-(n:Entity)
        WHERE n.uuid IN $uuids
        WITH e, collect(DISTINCT n.uuid) AS doomed_refs
        MATCH (e)<-[:SUPPORTED_BY]-(other:Entity)
        WITH e, doomed_refs, collect(DISTINCT other.uuid) AS all_refs
        WHERE size([x IN all_refs WHERE NOT (x IN doomed_refs)]) = 0
        RETURN collect(DISTINCT e.uuid) AS orphaned
        """,
        params={"uuids": node_uuids},
    )
    return [str(u) for u in (rows[0].get("orphaned") or [])] if rows else []


def set_demote_ttl_falkor(repo: Any, node_uuids: list[str], ttl_days: int) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION' AND n.ttl_expires IS NULL
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.ttl_expires = $expires
        RETURN collect(n.uuid) AS newly_demoted_uuids
        """,
        params={"uuids": node_uuids, "expires": falkor_future(days=ttl_days)},
    )
    return [str(u) for u in (rows[0].get("newly_demoted_uuids") or [])] if rows else []


def fetch_ttl_expired_session_uuids_falkor(
    repo: Any, *, session_id: str | None = None
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"now": falkor_now()}
    sess_clause = "AND n.session_id = $session_id" if session_id is not None else ""
    if session_id is not None:
        params["session_id"] = session_id
    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.scope = 'SESSION'
          AND n.ttl_expires IS NOT NULL AND n.ttl_expires < $now
          {sess_clause}
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        RETURN n.uuid AS uuid, n.name AS name, n.session_id AS session_id
        """,
        params=params,
    )


# ---- Conflict governance -------------------------------------------------------------------------

def set_conflict_falkor(
    repo: Any,
    node_uuid_a: str,
    node_uuid_b: str,
    new_group_id: str,
    *,
    initial_status: str = "pending_llm_review",
) -> tuple[str, int]:
    now = falkor_now()
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (a:Entity {{uuid: $uuid_a}}), (b:Entity {{uuid: $uuid_b}})
            WHERE {non_derived_view_cypher("a")}
              AND {non_derived_view_cypher("b")}
              AND {same_tenant_cypher("a", "b")}
            {_reTAINING_view_optional("a", "_rva")}
            {_reTAINING_view_optional("b", "_rvb")}
            WITH a, b, count(_rva) AS rva_cnt, count(_rvb) AS rvb_cnt
            WHERE rva_cnt = 0 AND rvb_cnt = 0
            WITH a, b,
              CASE
                WHEN a.conflict_group_id IS NOT NULL THEN a.conflict_group_id
                WHEN b.conflict_group_id IS NOT NULL THEN b.conflict_group_id
                ELSE $new_group_id
              END AS canonical_group_id,
              CASE
                WHEN a.conflict_group_id IS NOT NULL
                     AND b.conflict_group_id IS NOT NULL
                     AND a.conflict_group_id <> b.conflict_group_id
                THEN b.conflict_group_id
                ELSE null
              END AS retired_group_id
            OPTIONAL MATCH (orphan:Entity)
            WHERE retired_group_id IS NOT NULL
              AND orphan.conflict_group_id = retired_group_id
              AND {non_derived_view_cypher("orphan")}
            {_reTAINING_view_optional("orphan", "_rvo")}
            WITH a, b, canonical_group_id, orphan, count(_rvo) AS rvo_cnt
            WITH a, b, canonical_group_id,
                 collect(CASE WHEN orphan IS NOT NULL AND rvo_cnt = 0 THEN orphan ELSE null END) AS raw_orphans,
                 (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'unresolved') AS a_confirmed,
                 (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'unresolved') AS b_confirmed,
                 a.conflict_group_id IS NULL AS a_fresh,
                 b.conflict_group_id IS NULL AS b_fresh,
                 (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'pending_llm_review') AS a_was_pending,
                 (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'pending_llm_review') AS b_was_pending
            WITH a, b, canonical_group_id,
                 [o IN raw_orphans WHERE o IS NOT NULL] AS orphans,
                 a_confirmed, b_confirmed, a_fresh, b_fresh, a_was_pending, b_was_pending
            SET a.conflict_group_id = canonical_group_id,
                a.conflict_status = CASE WHEN a_confirmed THEN 'unresolved' ELSE $initial_status END,
                a.conflict_created_at = CASE WHEN a_fresh THEN $now
                                             ELSE coalesce(a.conflict_created_at, $now) END,
                a.conflict_confirmed_at = CASE WHEN NOT a_confirmed AND $initial_status = 'unresolved'
                                               THEN $now ELSE a.conflict_confirmed_at END,
                a.conflict_pending_since = CASE
                    WHEN NOT a_confirmed AND $initial_status = 'pending_llm_review' AND NOT a_was_pending
                    THEN $now ELSE a.conflict_pending_since END,
                b.conflict_group_id = canonical_group_id,
                b.conflict_status = CASE WHEN b_confirmed THEN 'unresolved' ELSE $initial_status END,
                b.conflict_created_at = CASE WHEN b_fresh THEN $now
                                             ELSE coalesce(b.conflict_created_at, $now) END,
                b.conflict_confirmed_at = CASE WHEN NOT b_confirmed AND $initial_status = 'unresolved'
                                               THEN $now ELSE b.conflict_confirmed_at END,
                b.conflict_pending_since = CASE
                    WHEN NOT b_confirmed AND $initial_status = 'pending_llm_review' AND NOT b_was_pending
                    THEN $now ELSE b.conflict_pending_since END
            FOREACH (o IN orphans |
                SET o.conflict_group_id = canonical_group_id,
                    o.conflict_pending_since = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_pending_since ELSE $now END,
                    o.conflict_status = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_status ELSE 'pending_llm_review' END,
                    o.conflict_created_at = coalesce(o.conflict_created_at, $now)
            )
            RETURN canonical_group_id,
                   2 + size([o IN orphans WHERE o.uuid <> b.uuid]) AS updated
            """,
            params={
                "uuid_a": node_uuid_a,
                "uuid_b": node_uuid_b,
                "new_group_id": new_group_id,
                "initial_status": initial_status,
                "now": now,
            },
        )
    if not rows:
        return new_group_id, 0
    return str(rows[0].get("canonical_group_id") or new_group_id), int(rows[0].get("updated", 0))


def set_conflict_group_status_falkor(repo: Any, group_id: str, status: str) -> int:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id = $group_id
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.conflict_status = $status
        RETURN count(n) AS updated
        """,
        params={"group_id": group_id, "status": status},
    )
    return int(rows[0].get("updated", 0)) if rows else 0


def set_conflict_member_status_falkor(
    repo: Any,
    group_id: str,
    node_uuid: str,
    *,
    from_status: str,
    to_status: str,
    namespace: str | None = None,
) -> bool:
    ns = str(namespace).strip() if namespace is not None else ""
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid = $uuid
          AND n.conflict_group_id = $group_id
          AND n.conflict_status = $from_status
          AND {tenant_scope_cypher("n")}
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.conflict_status = $to_status,
            n.conflict_confirmed_at = CASE WHEN $to_status = 'unresolved'
                                           THEN $now ELSE n.conflict_confirmed_at END
        RETURN count(n) AS updated
        """,
        params={
            "uuid": node_uuid,
            "group_id": group_id,
            "from_status": from_status,
            "to_status": to_status,
            "now": falkor_now(),
            **tenant_scope_params(ns or None),
        },
    )
    return bool(rows and int(rows[0].get("updated", 0)) > 0)


def remove_conflict_member_falkor(
    repo: Any,
    group_id: str,
    node_uuid: str,
    *,
    from_status: str,
    resolution_status: str = "false_positive",
    namespace: str | None = None,
    reviewed_uuids: list[str] | None = None,
) -> dict[str, Any]:
    ns = str(namespace).strip() if namespace is not None else ""
    tparams = tenant_scope_params(ns or None)
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (target:Entity)
            WHERE target.uuid = $uuid
              AND target.conflict_group_id = $group_id
              AND target.conflict_status = $from_status
              AND {tenant_scope_cypher("target")}
              AND {non_derived_view_cypher("target")}
            {_reTAINING_view_optional("target")}
            WITH target, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            OPTIONAL MATCH (o:Entity)
            WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
            WITH target, collect(o) AS others
            WHERE $reviewed_uuids IS NULL
               OR all(x IN others WHERE x.uuid IN $reviewed_uuids)
            SET target.conflict_group_id = null,
                target.conflict_status = $resolution_status
            WITH size(others) < 2 AS dissolved, [x IN others | x.uuid] AS remaining_uuids
            RETURN dissolved, remaining_uuids
            """,
            params={
                "uuid": node_uuid,
                "group_id": group_id,
                "from_status": from_status,
                "resolution_status": resolution_status,
                "reviewed_uuids": list(reviewed_uuids) if reviewed_uuids is not None else None,
                **tparams,
            },
        )
        if not rows:
            unreviewed: list[str] = []
            any_unreviewed = False
            if reviewed_uuids is not None:
                unreviewed_rows = repo.execute(
                    f"""
                    MATCH (o:Entity)
                    WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
                      AND NOT (o.uuid IN $reviewed_uuids)
                    RETURN o.uuid AS uuid, {tenant_scope_cypher("o")} AS visible
                    ORDER BY o.uuid
                    """,
                    params={
                        "group_id": group_id,
                        "uuid": node_uuid,
                        "reviewed_uuids": list(reviewed_uuids),
                        **tparams,
                    },
                )
                any_unreviewed = bool(unreviewed_rows)
                unreviewed = [
                    str(r["uuid"])
                    for r in unreviewed_rows
                    if r.get("uuid") and r.get("visible")
                ]
            return {
                "removed": False,
                "dissolved": False,
                "remaining_uuids": [],
                "reason": "unreviewed_members" if any_unreviewed else "member_changed",
                "unreviewed_uuids": unreviewed,
            }
        dissolved = bool(rows[0].get("dissolved"))
        remaining = [str(u) for u in (rows[0].get("remaining_uuids") or [])]
        if dissolved:
            repo.execute(
                f"""
                MATCH (m:Entity)
                WHERE m.conflict_group_id = $group_id
                  AND {tenant_scope_cypher("m")}
                  AND {non_derived_view_cypher("m")}
                {_reTAINING_view_optional("m")}
                WITH m, count(_rv) AS _rv_cnt
                WHERE _rv_cnt = 0
                SET m.conflict_group_id = null,
                    m.conflict_status = $resolution_status
                """,
                params={"group_id": group_id, "resolution_status": resolution_status, **tparams},
            )
        return {"removed": True, "dissolved": dissolved, "remaining_uuids": remaining}


def auto_resolve_settled_conflict_group_falkor(repo: Any, group_id: str) -> list[str]:
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (m:Entity)
            WHERE m.conflict_group_id = $group_id
            WITH collect(m) AS members
            WHERE size(members) > 0
              AND all(x IN members WHERE x.conflict_status = 'unresolved')
            UNWIND members AS m
            WITH m
            WHERE {non_derived_view_cypher("m")}
            {_reTAINING_view_optional("m")}
            WITH m, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            SET m.conflict_group_id = null,
                m.conflict_status = 'auto-resolved'
            RETURN collect(m.uuid) AS member_uuids
            """,
            params={"group_id": group_id},
        )
    if not rows:
        return []
    return [str(u) for u in (rows[0].get("member_uuids") or [])]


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
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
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
        {_reTAINING_view_optional("m")}
        WITH m, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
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
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 200))
    ns = str(namespace).strip() if namespace is not None else ""
    params: dict[str, Any] = {
        "status": status,
        "limit": safe_limit,
        **tenant_scope_params(ns or None),
    }
    cutoff_clause = ""
    if created_before is not None:
        params["created_before"] = encode_instant(created_before)
        cutoff_clause = "\nWHERE created_at < $created_before"
    order = "ASC" if oldest_first else "DESC"

    if include_all_members:
        group_rows = repo.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id IS NOT NULL
              AND ($status IS NULL OR n.conflict_status = $status)
              AND {tenant_scope_cypher("n")}
              AND {non_derived_view_cypher("n")}
            {_reTAINING_view_optional("n")}
            WITH n, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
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
            {_reTAINING_view_optional("m")}
            WITH m, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            RETURN m.conflict_group_id AS group_id,
                   collect({{
                       uuid: m.uuid,
                       name: m.name,
                       content: coalesce(m.summary, m.content, ''),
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
                "members": members_by_gid.get(gid, []),
            }
            for gid in gids
        ]

    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id IS NOT NULL
          AND ($status IS NULL OR n.conflict_status = $status)
          AND {tenant_scope_cypher("n")}
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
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
            repo, uid, neighbors, max_bridge_neighbours=max_bridge_neighbours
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


def resolve_conflict_group_falkor(
    repo: Any,
    conflict_group_id: str,
    action: str,
    *,
    keep_uuid: str | None = None,
    remove_uuid: str | None = None,
    resolution_status: str = "resolved",
    allow_promoted_removal: bool = False,
    namespace: str | None = None,
    max_bridge_neighbours: int = 20,
    summary_sha256_fn: Any,
    overlap_fn: Any,
    refused_exc_cls: type[Exception],
) -> dict[str, Any]:
    ns = str(namespace).strip() if namespace is not None else ""
    namespace_value = ns or None
    namespace_predicate = tenant_scope_cypher("n")
    namespace_params = tenant_scope_params(namespace_value)
    group_params = {"group_id": conflict_group_id, **namespace_params}

    if action == "keep_both":
        with repo.fence_locks.hold("conflict:governance"):
            rows = repo.execute(
                f"""
                MATCH (n:Entity)
                WHERE n.conflict_group_id = $group_id
                  AND {namespace_predicate}
                  AND {non_derived_view_cypher("n")}
                {_reTAINING_view_optional("n")}
                WITH n, count(_rv) AS _rv_cnt
                WHERE _rv_cnt = 0
                SET n.conflict_status = $resolution_status,
                    n.conflict_group_id = null
                RETURN count(n) AS resolved, collect(n.uuid) AS member_uuids
                """,
                params={**group_params, "resolution_status": resolution_status},
            )
        resolved = int(rows[0].get("resolved", 0)) if rows else 0
        member_uuids_written = (
            sorted(str(u) for u in (rows[0].get("member_uuids") or []) if u) if rows else []
        )
        return {
            "action": action,
            "group_id": conflict_group_id,
            "resolved": resolved,
            "removed_uuid": None,
            "removed_uuids": [],
            "bridged_edges": 0,
            "member_uuids": member_uuids_written,
        }

    if not keep_uuid:
        raise ValueError(f"action={action!r} requires keep_uuid")

    def validated_removals(rows: list[dict[str, Any]]) -> list[str]:
        member_uuids = {str(row.get("uuid") or "") for row in rows if row.get("uuid")}
        if keep_uuid not in member_uuids:
            raise ValueError(
                f"keep_uuid {keep_uuid!r} is not a member of conflict_group_id={conflict_group_id!r}"
            )
        if remove_uuid is None:
            remove_uuids = sorted(u for u in member_uuids if u != keep_uuid)
        else:
            if remove_uuid == keep_uuid:
                raise ValueError("remove_uuid cannot equal keep_uuid")
            if remove_uuid not in member_uuids:
                raise ValueError(
                    f"remove_uuid {remove_uuid!r} is not a member of "
                    f"conflict_group_id={conflict_group_id!r}"
                )
            remove_uuids = [remove_uuid]
        if not remove_uuids:
            raise ValueError("No removable members found in conflict group")
        if not allow_promoted_removal:
            promoted = sorted(
                (str(row.get("name") or "(unnamed)"), str(row.get("uuid") or ""))
                for row in rows
                if str(row.get("uuid") or "") in set(remove_uuids)
                and str(row.get("scope") or "") == "PROMOTED"
            )
            if promoted:
                raise ValueError(
                    "Refusing to GONE PROMOTED node(s): "
                    + ", ".join(f"{name} ({uid})" for name, uid in promoted)
                    + ". Pass allow_promoted_removal=True to override."
                )
        return remove_uuids

    members = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id = $group_id
          AND {namespace_predicate}
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        WITH n, {fence_key_cypher("n")} AS fence_key
        OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: fence_key}})
        RETURN n.uuid AS uuid, n.scope AS scope, n.name AS name,
               fence_key AS fence_key, coalesce(f.erasure_epoch, 0) AS fence_epoch
        """,
        params=group_params,
    )
    validated_removals(members)
    fence_keys = {
        str(r["uuid"]): str(r.get("fence_key") or "default") for r in members if r.get("uuid")
    }
    fence_epochs = {
        str(r["uuid"]): int(r.get("fence_epoch") or 0) for r in members if r.get("uuid")
    }
    copy_key = fence_keys.get(keep_uuid, "default")
    copy_epoch = fence_epochs.get(keep_uuid, 0)

    def work(tx: Any) -> dict[str, Any]:
        locked_rows = tx.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id = $group_id
              AND {namespace_predicate}
              AND {non_derived_view_cypher("n")}
            {_reTAINING_view_optional("n")}
            WITH n, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            RETURN n.uuid AS uuid, n.scope AS scope, n.name AS name,
                   {fence_key_cypher("n")} AS fence_key, n.freshness AS freshness,
                   n.content AS content, n.original_content AS original_content,
                   n.compressed_summary_sha256 AS marker, n.absorbed_from AS absorbed_from
            """,
            group_params,
        )
        by_uuid = {str(r["uuid"]): r for r in locked_rows if r.get("uuid")}
        if set(by_uuid) != set(fence_keys):
            raise refused_exc_cls(
                "member_changed",
                "the group's members changed since they were read: "
                + ", ".join(sorted(set(by_uuid) ^ set(fence_keys))),
            )
        try:
            remove_uuids = validated_removals(locked_rows)
        except Exception as exc:
            if isinstance(exc, refused_exc_cls):
                raise
            raise refused_exc_cls("member_changed", str(exc)) from exc
        keep_row = by_uuid[keep_uuid]
        if str(keep_row.get("fence_key") or "default") != copy_key:
            raise refused_exc_cls("fence_key_changed", f"keep {keep_uuid}")

        keep_content = str(keep_row.get("content") or "")
        keep_original = keep_row.get("original_content")
        keep_marker = keep_row.get("marker")
        keep_compressed = keep_row.get("freshness") == "COMPRESSED"
        absorbed_from = [str(u) for u in (keep_row.get("absorbed_from") or [])]

        new_absorbed_targets: list[str] = []
        set_original = False
        set_marker = False
        for target_uuid in remove_uuids:
            target = by_uuid[target_uuid]
            remove_content = str(target.get("content") or "")
            if not remove_content.strip() or target_uuid in absorbed_from:
                continue
            if action == "discard_new" and overlap_fn(keep_content, remove_content) >= 0.85:
                continue
            if str(target.get("fence_key") or "default") != copy_key:
                raise refused_exc_cls(
                    "fence_key_mismatch",
                    f"{target_uuid} is in another erasure namespace than keep {keep_uuid}",
                )
            absorbed_date = _today_iso()
            block = (
                f"{ABSORBED_BLOCK_SEPARATOR}{target_uuid}) on {absorbed_date} ---\n"
                f"{remove_content}"
            )
            merged = f"{keep_content}{block}"
            next_original, next_marker = keep_original, keep_marker
            if keep_compressed:
                if keep_original is not None and keep_marker == summary_sha256_fn(keep_content):
                    next_original = f"{keep_original}{block}"
                    next_marker = summary_sha256_fn(merged)
                    set_original = True
                else:
                    next_marker = None
                set_marker = True
            elif keep_original is None and keep_content:
                next_original = keep_content
                set_original = True
            keep_content = merged
            keep_original, keep_marker = next_original, next_marker
            absorbed_from.append(target_uuid)
            new_absorbed_targets.append(target_uuid)

        bridge_sources = []
        bridge_pairs: dict[tuple[str, str], dict[str, str]] = {}
        bridge_skipped_hubs = []
        for removed_uuid in remove_uuids:
            neighbors = _eligible_bridge_neighbors_falkor(
                tx,
                removed_uuid,
                remove_uuids,
                max_bridge_neighbours=max_bridge_neighbours,
                namespace=namespace_value,
            )
            bridge_sources.append({"removed_uuid": removed_uuid, "neighbors": neighbors})
            if len(neighbors) > max_bridge_neighbours:
                bridge_skipped_hubs.append(removed_uuid)
                continue
            for a, b in combinations(neighbors, 2):
                if (a, b) not in bridge_pairs:
                    bridge_pairs[a, b] = {
                        "a": a,
                        "b": b,
                        "uuid": uuid4().hex,
                        "source": removed_uuid,
                    }

        keep_set_parts = [
            "k.content = $keep_content",
            "k.absorbed_from = coalesce(k.absorbed_from, []) + $new_absorbed_targets",
        ]
        atomic_params: dict[str, Any] = {
            **group_params,
            "keep_uuid": keep_uuid,
            "remove_uuids": remove_uuids,
            "resolution_status": resolution_status,
            "allow_promoted": bool(allow_promoted_removal),
            "need_absorb": bool(new_absorbed_targets),
            "keep_content": keep_content,
            "new_absorbed_targets": new_absorbed_targets,
            "is_discard_new": action == "discard_new",
            "bridge_sources": bridge_sources,
            "bridge_pairs": list(bridge_pairs.values()),
            "excluded": remove_uuids,
            "cap_plus_one": max_bridge_neighbours + 1,
            "bridge_now": falkor_now(),
        }
        if set_original:
            keep_set_parts.append("k.original_content = $keep_original")
            atomic_params["keep_original"] = keep_original
        if set_marker:
            keep_set_parts.append("k.compressed_summary_sha256 = $keep_marker")
            atomic_params["keep_marker"] = keep_marker

        # The native fence serializes this copy against erasure. Only a single graph
        # command can roll back the conflict mutation and its bridge writes together.
        atomic_rows = tx.execute(
            f"""
            OPTIONAL MATCH (k:Entity {{uuid: $keep_uuid}})
            WHERE {namespace_predicate.replace("n.", "k.")}
              AND {non_derived_view_cypher("k")}
              AND (NOT $need_absorb
                   OR all(t IN $new_absorbed_targets
                          WHERE NOT (t IN coalesce(k.absorbed_from, []))))
            {_reTAINING_view_optional("k")}
            WITH k, count(_rv) AS _k_rv
            WITH CASE WHEN k IS NOT NULL AND _k_rv = 0 THEN [k] ELSE [] END AS keep_list
            OPTIONAL MATCH (rem:Entity)
            WHERE rem.conflict_group_id = $group_id AND rem.uuid IN $remove_uuids
              AND {namespace_predicate.replace("n.", "rem.")}
              AND {non_derived_view_cypher("rem")}
              AND ($allow_promoted OR coalesce(rem.scope, '') <> 'PROMOTED')
            {_reTAINING_view_optional("rem")}
            WITH keep_list, rem, count(_rv) AS _r_rv
            WITH keep_list,
                 [x IN collect(CASE WHEN rem IS NOT NULL AND _r_rv = 0 THEN rem ELSE null END)
                  WHERE x IS NOT NULL] AS rem_list
            OPTIONAL MATCH (grp:Entity)
            WHERE grp.conflict_group_id = $group_id
              AND NOT (grp.uuid IN $remove_uuids)
              AND {namespace_predicate.replace("n.", "grp.")}
              AND {non_derived_view_cypher("grp")}
            {_reTAINING_view_optional("grp")}
            WITH keep_list, rem_list, grp, count(_rv) AS _g_rv
            WITH keep_list, rem_list,
                 [x IN collect(CASE WHEN grp IS NOT NULL AND _g_rv = 0 THEN grp ELSE null END)
                  WHERE x IS NOT NULL] AS rest_list
            WITH keep_list, rem_list, rest_list,
                 ((NOT $need_absorb OR size(keep_list) = 1)
                  AND size(rem_list) = size($remove_uuids)) AS can_apply
            UNWIND $bridge_sources AS expected
            OPTIONAL MATCH (n:Entity {{uuid: expected.removed_uuid}})
            {_bridge_neighbor_read(
                scoped=namespace_value is not None,
                carry="keep_list, rem_list, rest_list, can_apply, expected, ",
            )}
            WITH keep_list, rem_list, rest_list, can_apply, expected,
                 collect(DISTINCT uuid)[0..$cap_plus_one] AS observed
            WITH keep_list, rem_list, rest_list, can_apply,
                 count(CASE WHEN size(observed) = size(expected.neighbors)
                             AND all(u IN observed WHERE u IN expected.neighbors) THEN 1 END)
                    = size($bridge_sources) AS bridges_match
            WITH keep_list, rem_list, rest_list, bridges_match,
                 can_apply AND bridges_match AS can_apply
            FOREACH (k IN CASE WHEN can_apply AND $need_absorb THEN keep_list ELSE [] END |
                SET {", ".join(keep_set_parts)}
            )
            FOREACH (rem IN CASE WHEN can_apply THEN rem_list ELSE [] END |
                SET rem.freshness = 'GONE',
                    rem.conflict_status = $resolution_status,
                    rem.conflict_group_id = null
            )
            FOREACH (grp IN CASE WHEN can_apply THEN rest_list ELSE [] END |
                SET grp.conflict_status = $resolution_status,
                    grp.conflict_group_id = null
            )
            FOREACH (k IN CASE WHEN can_apply AND $is_discard_new THEN keep_list ELSE [] END |
                SET k.sharpness = CASE
                        WHEN k.sharpness IS NULL THEN 0.0
                        WHEN toFloat(k.sharpness) - 0.1 < 0.0 THEN 0.0
                        ELSE toFloat(k.sharpness) - 0.1 END,
                    k.pending_review = true
            )
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match
            UNWIND CASE WHEN can_apply AND size($bridge_pairs) > 0
                        THEN $bridge_pairs ELSE [null] END AS bridge
            OPTIONAL MATCH (a:Entity {{uuid: bridge.a}})
            OPTIONAL MATCH (b:Entity {{uuid: bridge.b}})
            OPTIONAL MATCH (a)-[existing:{adjacency_edge_pattern()}]-(b)
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b,
                 count(existing) AS adjacent
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b,
                 can_apply AND bridge IS NOT NULL AND a IS NOT NULL AND b IS NOT NULL
                     AND adjacent = 0 AS can_bridge
            FOREACH (_ IN CASE WHEN can_bridge THEN [1] ELSE [] END |
                CREATE (a)-[:RELATES_TO {{
                    uuid: bridge.uuid, type: 'bridged', bridged_from: bridge.source,
                    weight: 1.0, source: 'system-derived', scope: 'PERSISTENT',
                    created_at: $bridge_now, last_traversed: $bridge_now
                }}]->(b)
            )
            RETURN can_apply, bridges_match,
                   size(keep_list) AS keep_matched,
                   [x IN rem_list | x.uuid] AS removed_uuids,
                   CASE WHEN can_apply THEN size(rest_list) ELSE 0 END AS resolved,
                   sum(CASE WHEN can_bridge THEN 1 ELSE 0 END) AS edges_bridged
            """,
            atomic_params,
        )
        if not atomic_rows or not atomic_rows[0].get("can_apply"):
            if atomic_rows and atomic_rows[0].get("bridges_match") is False:
                raise refused_exc_cls(
                    "member_changed", "bridge neighbors changed during the resolve"
                )
            if new_absorbed_targets and (not atomic_rows or int(atomic_rows[0].get("keep_matched") or 0) != 1):
                raise refused_exc_cls("keep_changed", f"absorb into {keep_uuid} matched nothing")
            raise refused_exc_cls(
                "member_changed", "a member left the group or was promoted during the resolve"
            )
        removed_uuids = sorted(
            str(u) for u in (atomic_rows[0].get("removed_uuids") or []) if str(u)
        )
        resolved = int(atomic_rows[0].get("resolved") or 0)

        return {
            "action": action,
            "group_id": conflict_group_id,
            "resolved": resolved,
            "removed_uuid": removed_uuids[0] if removed_uuids else None,
            "removed_uuids": removed_uuids,
            "bridged_edges": int(atomic_rows[0].get("edges_bridged") or 0),
            "bridge_skipped_hubs": bridge_skipped_hubs,
            "member_uuids": sorted(by_uuid),
        }

    try:
        return execute_copy_fenced(repo, copy_key, copy_epoch, sorted(fence_keys), work)
    except CopyFenced as fenced:
        raise refused_exc_cls(
            "erasure_fence", f"{fenced.reason}; retry after the erasure finishes"
        ) from fenced
