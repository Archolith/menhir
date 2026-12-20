"""Segregated FalkorDBLite queries for remaining CorrelationQueries and EpisodeLifecycleRepository methods."""

from __future__ import annotations

import re
from typing import Any

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.namespace import (
    edge_create_namespace_cypher,
    edge_create_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.retention import same_tenant_cypher
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_future, falkor_now

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

VECTOR_RECEIPT_CURRENT_FALKOR = (
    "n.ingest_embedding_input_version = $embedding_version"
    " AND n.ingest_embedding_input_sha256 IS NOT NULL"
    " AND size(string.matchRegEx(toString(n.ingest_embedding_input_sha256), '^[0-9a-f]{64}$')) > 0"
    " AND n.ingest_embedding_input_at IS NOT NULL"
    " AND n.ingest_embedding_input_at = n.content_embedding_at"
)


def _safe_ident(value: str, kind: str) -> str:
    if not _SAFE_IDENT_RE.match(value):
        raise ValueError(f"Unsafe Cypher {kind}: {value!r}")
    return value


# ---- CorrelationQueries Falkor helpers -----------------------------------------------------------

def create_related_to_edge_falkor(
    repo: Any,
    source_uuid: str,
    target_uuid: str,
    *,
    similarity: float,
    source: str,
    write_namespace: str | None = None,
) -> bool:
    low_uuid, high_uuid = sorted((str(source_uuid), str(target_uuid)))
    now = falkor_now()
    # Use an explicit optional relationship match. Falkor's pattern-comprehension
    # form can miss the existing edge between two already-bound nodes on retry.
    rows = repo.execute(
        f"""
        MATCH (a:Entity {{uuid: $low_uuid}})
        MATCH (b:Entity {{uuid: $high_uuid}})
        WHERE {same_tenant_cypher("a", "b")}
        OPTIONAL MATCH (a)-[e:RELATES_TO {{type: 'correlation'}}]-(b)
        WITH a, b, collect(DISTINCT e) AS existing, count(e) AS existing_count
        FOREACH (e IN existing |
            SET e.similarity = CASE
                    WHEN $similarity > e.similarity THEN $similarity
                    ELSE e.similarity
                END,
                e.weight = CASE
                    WHEN $similarity > e.weight THEN $similarity
                    ELSE e.weight
                END,
                e.last_traversed = $now
        )
        WITH a, b, existing_count
        WHERE existing_count = 0
        MERGE (a)-[r:RELATES_TO {{type: 'correlation'}}]->(b)
        ON CREATE SET
            r.similarity = $similarity,
            r.source = $source,
            r.scope = 'PERSISTENT',
            r.weight = $similarity,
            r.created_at = $now,
            r.last_traversed = $now,
            r.namespace = {edge_create_namespace_cypher("a", "b")}
        RETURN r.type AS edge_type
        """,
        params={
            "low_uuid": low_uuid,
            "high_uuid": high_uuid,
            "similarity": similarity,
            "source": source,
            "now": now,
            **edge_create_scope_params(write_namespace),
        },
    )
    return bool(rows)


def capture_node_state_falkor(repo: Any, uuid: str) -> dict[str, Any] | None:
    rows = repo.execute(
        """
        MATCH (n {uuid: $u})
        OPTIONAL MATCH (n)-[r]-(peer)
        WITH n, r, peer,
             CASE WHEN r IS NULL THEN NULL
                  WHEN id(startNode(r)) = id(n) THEN 'out' ELSE 'in' END AS direction
        RETURN n.uuid AS uuid,
               labels(n) AS labels,
               properties(n) AS properties,
               collect(CASE WHEN r IS NULL THEN NULL ELSE {
                   type: type(r),
                   direction: direction,
                   properties: properties(r),
                   peer_uuid: peer.uuid,
                   peer_labels: labels(peer),
                   peer_identity: coalesce(peer.uuid, peer.name, toString(id(peer)))
               } END) AS relationships
        """,
        params={"u": uuid},
    )
    if not rows:
        return None
    row = dict(rows[0])
    rels = [dict(r) for r in (row.get("relationships") or []) if r]
    from menhir.domain import merge_snapshot as ms

    return ms.encode_node(
        uuid=str(row["uuid"]),
        labels=list(row.get("labels") or []),
        properties=dict(row.get("properties") or {}),
        relationships=rels,
    )


def record_source_embedding_failures_falkor(repo: Any, episode_uuids: list[str]) -> int:
    rows = repo.execute(
        """
        MATCH (n:Episodic)
        WHERE n.uuid IN $uuids
        SET n.source_embedding_failures = coalesce(n.source_embedding_failures, 0) + 1,
            n.source_embedding_last_failed_at = $now
        RETURN count(n) AS updated
        """,
        params={"uuids": episode_uuids, "now": falkor_now()},
    )
    return int(rows[0].get("updated", 0)) if rows else 0


def erasure_compensation_pending_falkor(repo: Any, episode_uuid: str) -> bool:
    rows = repo.execute(
        """
        MATCH (n:Episodic {uuid: $episode_uuid})
        WHERE n.erasure_compensation_pending = true
        MATCH (t:Episodic {uuid: n.resolved_episode_uuid})
        RETURN count(n) AS c
        """,
        params={"episode_uuid": episode_uuid},
    )
    return bool(rows) and int(rows[0].get("c") or 0) > 0


def clear_erasure_compensation_falkor(repo: Any, episode_uuid: str) -> bool:
    rows = repo.execute(
        """
        MATCH (n:Episodic {uuid: $episode_uuid})
        OPTIONAL MATCH (t:Episodic {uuid: n.resolved_episode_uuid})
        WITH n, count(t) AS t_cnt
        WHERE t_cnt = 0
        REMOVE n.erasure_compensation_pending
        RETURN count(n) AS c
        """,
        params={"episode_uuid": episode_uuid},
    )
    return bool(rows) and int(rows[0].get("c") or 0) > 0


def find_unlinked_erased_twin_falkor(
    repo: Any,
    *,
    episode_uuid: str,
    name: Any,
    since: Any,
    tenant: str,
) -> list[dict[str, Any]]:
    return repo.execute(
        f"""
        MATCH (e:Episodic)
        WHERE e.uuid <> $episode_uuid
          AND {tenant_scope_cypher("e")}
          AND e.name = $name
          AND e.created_at >= $since
          AND e.processing_state IS NULL
        OPTIONAL MATCH (q:Episodic)
        WHERE q.resolved_episode_uuid = e.uuid
        WITH e, count(q) AS q_cnt
        WHERE q_cnt = 0
        RETURN e.uuid AS uuid
        """,
        params={
            "episode_uuid": episode_uuid,
            "name": name,
            "since": since,
            **tenant_scope_params(tenant),
        },
    )


def list_unlinked_erased_queue_nodes_falkor(repo: Any, limit: int) -> list[str]:
    rows = repo.execute(
        """
        MATCH (n:Episodic)
        WHERE (n['erased_at'] IS NOT NULL OR n.processing_substage = 'deleted_by_user')
          AND n.resolved_episode_uuid IS NULL
          AND n.erasure_compensation_checked IS NULL
          AND coalesce(n.erased_at, '1970-01-01T00:00:00.000000+00:00') < $cutoff
        RETURN n.uuid AS uuid
        LIMIT $limit
        """,
        params={"cutoff": falkor_cutoff(hours=1), "limit": int(limit)},
    )
    return [str(row["uuid"]) for row in rows if row.get("uuid")]


def source_embedding_match_falkor(extra_where: str) -> str:
    """Apply the same eligibility checks before pagination and snapshot aggregation."""
    from menhir.infrastructure.episode_lifecycle_core import source_embedding_base_cypher

    # Keep retired episodes available to historical vector searches, just as on Neo4j.
    visibility = default_recall_visibility_cypher(
        "n", include_retired=True, incoming_evidence="view_evidence", native=True
    )
    return f"""
        MATCH (n:Episodic)
        WHERE {" AND ".join(source_embedding_base_cypher())} AND ({extra_where})
        OPTIONAL MATCH (em:ErasureMarker)
        WHERE em.subject_uuid = n.uuid
        WITH n, em WHERE em IS NULL
        CALL {{ WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence }}
        WITH n, ({visibility}) AS visible WHERE visible
    """


def list_episodes_missing_content_embedding_falkor(
    repo: Any,
    *,
    namespace: str | None,
    model: str | None,
    after_uuid: str | None,
    ready_only: bool,
    settled_only: bool,
    max_failures: int | None,
    failure_cooldown_days: int,
    limit: int,
) -> list[dict[str, Any]]:
    where = [
        "(n.content_embedding IS NULL OR ($model IS NOT NULL"
        " AND coalesce(n.content_embedding_model, '') <> $model))",
        "($after_uuid IS NULL OR n.uuid > $after_uuid)",
        "($ready_only = false OR n.processing_state = 'READY')",
        "($settled_only = false OR n.processing_state IN ['READY', 'FAILED'])",
        "($max_failures IS NULL OR coalesce(n.source_embedding_failures, 0) < $max_failures"
        " OR (n.source_embedding_last_failed_at IS NOT NULL"
        "     AND n.source_embedding_last_failed_at < $failure_cutoff))",
        tenant_scope_cypher("n"),
    ]
    return list(
        repo.execute(
            f"""
            {source_embedding_match_falkor(" AND ".join(where))}
            RETURN n.uuid AS uuid, n.content AS content
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params={
                "limit": limit,
                "after_uuid": after_uuid,
                "model": model,
                "ready_only": bool(ready_only),
                "settled_only": bool(settled_only),
                "max_failures": max_failures,
                "failure_cutoff": falkor_cutoff(days=failure_cooldown_days),
                **tenant_scope_params(namespace),
            },
        )
    )


def list_episodes_needing_reembed_falkor(
    repo: Any,
    *,
    namespaces: list[str],
    model: str,
    uuids: list[str] | None,
    after_uuid: str | None,
    limit: int,
) -> list[dict[str, object]]:
    where = f"""
        {fence_key_cypher("n")} IN $namespaces
        AND n.processing_state IN ['READY', 'FAILED']
        AND ($uuids IS NULL OR n.uuid IN $uuids)
        AND ($after_uuid IS NULL OR n.uuid > $after_uuid)
        AND NOT (coalesce(size(n.content_embedding), 0) > 0
                 AND coalesce(n.content_embedding_model, '') = $model
                 AND {VECTOR_RECEIPT_CURRENT_FALKOR})
    """
    return list(
        repo.execute(
            f"""
            {source_embedding_match_falkor(where)}
            RETURN n.uuid AS uuid, n.content AS content, {fence_key_cypher("n")} AS namespace,
                   toString(n.content_embedding_at) AS content_embedding_at
            ORDER BY n.uuid
            LIMIT $limit
            """,
            params={
                "namespaces": list(namespaces),
                "model": model,
                "uuids": list(uuids) if uuids is not None else None,
                "after_uuid": after_uuid,
                "limit": limit,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            },
        )
    )


def reembed_scope_state_falkor(
    repo: Any, namespaces: list[str]
) -> dict[str, dict[str, int]]:
    fence_rows = repo.execute(
        """
        UNWIND $namespaces AS namespace
        OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
        RETURN namespace, coalesce(size(f.erasing_ops), 0) AS erasing
        """,
        params={"namespaces": list(namespaces)},
    )
    in_flight_rows = repo.execute(
        f"""
        MATCH (n:Episodic)
        WHERE {menhir_queue_episode_cypher()}
          AND n.processing_state IN ['PENDING', 'ENRICHING']
        WITH {fence_key_cypher("n")} AS namespace, count(n) AS in_flight
        WHERE namespace IN $namespaces
        RETURN namespace, in_flight
        """,
        params={"namespaces": list(namespaces)},
    )
    in_flight_map = {str(r["namespace"]): int(r["in_flight"] or 0) for r in in_flight_rows}
    return {
        str(row["namespace"]): {
            "erasing": int(row["erasing"] or 0),
            "in_flight": in_flight_map.get(str(row["namespace"]), 0),
        }
        for row in fence_rows
    }


def clear_uncompleted_twin_link_falkor(
    executor: Any, episode_uuid: str, resolved_episode_uuid: str
) -> bool:
    check = executor.execute(
        """
        MATCH (n:Episodic {uuid: $episode_uuid})
        WHERE n.resolved_episode_uuid = $resolved
        OPTIONAL MATCH (em:ErasureMarker {subject_uuid: n.uuid})
        WITH n, count(em) AS em_cnt
        WHERE em_cnt = 0
        OPTIONAL MATCH (g:Episodic {uuid: $resolved})
        WHERE g.processing_state IS NULL
        OPTIONAL MATCH (g)-[:MENTIONS]->(ge:Entity)
        WITH n, g, count(ge) AS ge_cnt
        WHERE g IS NULL OR NOT (
            coalesce(n.resolved_extraction_outcome, '') IN ['empty_by_policy', 'empty_by_llm']
            OR ge_cnt > 0
        )
        REMOVE n.resolved_episode_uuid, n.resolved_extraction_outcome,
               n.resolved_policy_empty_reason, n.resolved_self_bound
        RETURN count(n) AS cleared
        """,
        params={"episode_uuid": episode_uuid, "resolved": resolved_episode_uuid},
    )
    if not check or int(check[0].get("cleared") or 0) == 0:
        return False
    # Delete the twin only if it is empty and unreferenced
    can_del = executor.execute(
        """
        MATCH (d:Episodic {uuid: $resolved})
        WHERE d.processing_state IS NULL
          AND coalesce(d.menhir_memory_uuid, $episode_uuid) = $episode_uuid
        OPTIONAL MATCH (d)-[:MENTIONS]->(me:Entity)
        OPTIONAL MATCH (:Entity)-[rel:RELATES_TO]->(:Entity)
        WHERE d.uuid IN coalesce(rel.episodes, [])
        OPTIONAL MATCH (o:Episodic)
        WHERE o.resolved_episode_uuid = d.uuid AND o.uuid <> $episode_uuid
        OPTIONAL MATCH (d)-[x]-()
        WHERE NOT (type(x) = 'READ_CONTEXT' AND id(startNode(x)) = id(d))
        WITH d, count(me) + count(rel) + count(o) + count(x) AS blockers
        WHERE blockers = 0
        OPTIONAL MATCH (d)-[rc:READ_CONTEXT]->()
        WITH d, collect(rc) AS rcs
        FOREACH (r IN rcs | DELETE r)
        DELETE d
        RETURN 1 AS deleted
        """,
        params={"episode_uuid": episode_uuid, "resolved": resolved_episode_uuid},
    )
    _ = can_del
    return True


def mark_episode_pending_retry_after_falkor(retry_after_s: int) -> str:
    return falkor_future(seconds=int(max(0, retry_after_s)))


def fetch_linked_entities_for_episode_falkor(
    repo: Any, episode_uuid: str
) -> list[dict[str, Any]]:
    return list(
        repo.execute(
            f"""
            MATCH (a:Episodic)
            OPTIONAL MATCH (a)-[:ADMITTED_ON]->(te:TurnEvidence {{turn_id: $episode_uuid}})
            WITH a, count(te) AS te_cnt
            WHERE a.uuid = $episode_uuid OR te_cnt > 0
            OPTIONAL MATCH (g:Episodic {{uuid: a.resolved_episode_uuid}})
            WITH collect(DISTINCT a) + collect(DISTINCT g) AS anchors
            UNWIND anchors AS e
            MATCH (e)-[]-(n:Entity)
            WHERE {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={"episode_uuid": episode_uuid},
        )
    )
