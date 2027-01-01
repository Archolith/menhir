"""Decay candidates, compression, and rehydration.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.namespace import (
    adjacency_write_scope_cypher,
    same_memory_scope_params,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.retention import canonical_tenant_cypher
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.publish_fence import execute_copy_fenced
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _reTAINING_view_optional, _harmful_allowed_scalar, _today_iso, _lifecycle_mutation_protection_scalar,
)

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


def increment_edge_weights_falkor(
    repo: Any, edge_uuids: list[str], *, namespace: str | None = None
) -> int:
    start = end = scope = ""
    params: dict[str, Any] = {"edge_uuids": list(dict.fromkeys(edge_uuids)), "now": falkor_now()}
    if namespace is not None:
        start, end = "a", "b"
        scope = f"AND {adjacency_write_scope_cypher(dialect=FALKOR)}"
        params.update(tenant_scope_params(namespace))
        params.update(same_memory_scope_params())
    rows = repo.execute(
        f"""
        MATCH ({start})-[r:{adjacency_edge_pattern()}]->({end})
        WHERE r.uuid IN $edge_uuids {scope}
        SET r.weight = CASE
                WHEN coalesce(toFloat(r.weight), 1.0) + 0.1 < 5.0
                THEN coalesce(toFloat(r.weight), 1.0) + 0.1
                ELSE 5.0
            END,
            r.last_traversed = $now
        RETURN count(r) AS edges_updated
        """,
        params=params,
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
    # MemoryTypePolicy decides TEMPORAL by target_date, not edge count.
    query = f"""
        MATCH (n:Entity)
        WHERE n.scope = 'PERSISTENT'
          AND n.freshness = $freshness
          AND {recency} IS NOT NULL AND {recency} < $cutoff
          AND (coalesce(toInteger(n.edge_count), 0) < $max_edge_count OR n.type = 'TEMPORAL')
          AND NOT coalesce(n.rederive_pending, false)
          AND NOT coalesce(n.decay_exempt, false)
          {sharpness_clause}
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {row_erasure_gate_cypher("n", "n")}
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
               coalesce(n.decay_exempt, false) AS decay_exempt,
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
    read_epoch: int,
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
          AND NOT coalesce(n.decay_exempt, false)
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


def fetch_rehydration_state_falkor(
    repo: Any, node_uuid: str, *, namespace: str | None = None
) -> dict[str, object]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        WHERE {verified_memory_scope_cypher("n")}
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
               coalesce(f.erasure_epoch, 0) AS fence_epoch,
               true AS found,
               coalesce(n.rederive_pending, false) AS rederive_pending
        """,
        params={"node_uuid": node_uuid, **tenant_scope_params(namespace)},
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
            "found": False,
            "rederive_pending": False,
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
    read_epoch: int,
    namespace: str | None = None,
) -> list[dict[str, Any]]:
    query = f"""
        MATCH (n:Entity {{uuid: $node_uuid}})
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_lifecycle_mutation_protection_scalar("n")}) AS _lifecycle_ok
        WHERE _rv_cnt = 0 AND _lifecycle_ok
          AND {verified_memory_scope_cypher("n")}
          AND n.scope = 'PERSISTENT' AND n.freshness = 'COMPRESSED'
          AND NOT coalesce(n.rederive_pending, false)
          AND ($updated_content IS NULL OR (
                coalesce(n.content, '') = coalesce($read_summary, '')
                AND coalesce(n.original_content, '') = coalesce($read_base, '')))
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
        **tenant_scope_params(namespace),
    }
    if updated_content is None:
        return repo.execute(query, params=params)
    sources = [node_uuid, *(u for u in source_uuids if u)]
    return execute_copy_fenced(
        repo, None, read_epoch, sources,
        lambda tx: tx.execute(query, params), key_from_uuid=node_uuid,
    )
