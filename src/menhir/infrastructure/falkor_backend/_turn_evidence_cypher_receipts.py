"""Snapshot receipt and report-integrity builders.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.graphiti_replay_receipt import GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.domain.ingest_manifest import (
    Coverage, NamespaceReceiptCounts, Outcome, ReceiptInventory,
)
from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.base.graph_reads import CROSS_NAMESPACE_QUERY
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
    VECTOR_RECEIPT_CURRENT_FALKOR,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_core import _epoch_millis

def read_snapshot_receipts_falkor(
    graph: Any,
    namespaces: list[str],
    *,
    max_embedding_failures: int,
    embedding_model: str | None = None,
    source_capture_version: int,
    source_embedding_population_clauses: list[str],
) -> tuple[ReceiptInventory, Coverage | None]:
    """FalkorDBLite equivalent of ``ingest_receipt_inventory.read_snapshot_receipts``."""
    fence_rows = graph.execute(
        """
        UNWIND $namespaces AS namespace
        OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
        WHERE coalesce(size(f.erasing_ops), 0) > 0
        RETURN namespace, count(f) > 0 AS erasure_active
        """,
        params={"namespaces": namespaces},
    )
    erasure_active_map = {str(r["namespace"]): bool(r["erasure_active"]) for r in fence_rows}
    open_namespaces = [ns for ns in namespaces if not erasure_active_map.get(ns, False)]

    observed_counts: dict[str, dict[str, int]] = {}
    if open_namespaces:
        q_rows = graph.execute(
            f"""
            MATCH (n:Episodic)
            WHERE {menhir_queue_episode_cypher()}
              AND n.uuid IS NOT NULL
              AND n.processing_state IS NOT NULL
              AND NOT coalesce(n.is_evidence_projection, false)
              AND {EPISODE_NOT_ERASED}
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN $open_namespaces
            OPTIONAL MATCH (em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH namespace, n, count(em) AS em_cnt
            WHERE em_cnt = 0
            OPTIONAL MATCH (g:Episodic {{uuid: n.resolved_episode_uuid, menhir_memory_uuid: n.uuid}})
            WHERE {fence_key_cypher("g")} = namespace
              AND g.erased_at IS NULL AND coalesce(g.processing_substage, '') <> 'deleted_by_user'
              AND g.ingest_graphiti_receipt_schema_version = $graphiti_receipt_schema_version
            OPTIONAL MATCH (gem:ErasureMarker {{subject_uuid: g.uuid}})
            WITH namespace, n,
                 coalesce(size(n.content_embedding), 0) > 0 AS has_vector,
                 collect(CASE WHEN g IS NOT NULL AND gem IS NULL
                              THEN g.ingest_graphiti_replay_outcome ELSE null END) AS raw_caps
            WITH namespace, n, has_vector,
                 [c IN raw_caps WHERE c IS NOT NULL][..2] AS graphiti_captures
            RETURN namespace,
                count(n) AS queue_episodes,
                count(CASE WHEN n.processing_state = 'READY' THEN 1 END) AS ready_episodes,
                count(CASE WHEN n.processing_state = 'FAILED' THEN 1 END) AS failed_episodes,
                count(CASE WHEN n.content IS NOT NULL AND n.ingest_source_capture_version = $source_version
                           THEN 1 END) AS queue_source_receipts,
                count(CASE WHEN has_vector THEN 1 END) AS source_memory_vectors,
                count(CASE WHEN has_vector AND n.content IS NOT NULL AND {VECTOR_RECEIPT_CURRENT_FALKOR}
                           THEN 1 END) AS source_memory_vector_receipts,
                count(CASE WHEN graphiti_captures = ['unavailable'] THEN 1 END) AS graphiti_replay_unavailable,
                count(CASE WHEN graphiti_captures = ['failed'] THEN 1 END) AS graphiti_replay_failed
            """,
            params={
                "open_namespaces": open_namespaces,
                "source_version": source_capture_version,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
                "graphiti_receipt_schema_version": GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
            },
        )
        for r in q_rows:
            ns = str(r["namespace"])
            observed_counts[ns] = {
                k: int(r.get(k) or 0) for k in NamespaceReceiptCounts.model_fields
            }

    outcomes: dict[Outcome, int] = {}
    if open_namespaces:
        pop_clauses = [
            c for c in source_embedding_population_clauses if "EXISTS {" not in c
        ]
        pop_where = " AND ".join(pop_clauses)
        emb_rows = graph.execute(
            f"""
            MATCH (n)
            WHERE {pop_where}
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN $open_namespaces
            OPTIONAL MATCH (em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH namespace, n, count(em) AS em_cnt
            WHERE em_cnt = 0
            WITH namespace, coalesce(size(n.content_embedding), 0) > 0 AS has_vector, n
            WITH namespace, CASE
                WHEN has_vector AND {VECTOR_RECEIPT_CURRENT_FALKOR}
                    AND coalesce(n.content_embedding_model, '') = $embedding_model
                    THEN 'complete'
                WHEN has_vector AND coalesce(n.content_embedding_model, '') <> $embedding_model
                    THEN 'stale'
                WHEN coalesce(n.source_embedding_failures, 0) >= $max_embedding_failures
                    THEN 'failed'
                WHEN NOT has_vector AND NOT (n.processing_state IN ['READY', 'FAILED'])
                    THEN 'unknown'
                WHEN has_vector AND n.ingest_embedding_input_version IS NULL THEN 'unknown'
                ELSE 'stale'
            END AS outcome
            RETURN namespace, outcome, count(*) AS units
            """,
            params={
                "open_namespaces": open_namespaces,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
                "max_embedding_failures": max_embedding_failures,
                "embedding_model": embedding_model,
            },
        )
        for r in emb_rows:
            outcome = r["outcome"]
            outcomes[outcome] = outcomes.get(outcome, 0) + int(r["units"] or 0)

    # Re-check fence after reads (same TOCTOU guard as Neo4j query)
    fence_after = graph.execute(
        """
        UNWIND $namespaces AS namespace
        OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
        WHERE coalesce(size(f.erasing_ops), 0) > 0
        RETURN namespace, count(f) > 0 AS erasure_active
        """,
        params={"namespaces": namespaces},
    )
    for r in fence_after:
        ns = str(r["namespace"])
        if bool(r["erasure_active"]):
            erasure_active_map[ns] = True

    by_namespace: dict[str, NamespaceReceiptCounts | None] = {}
    for ns in namespaces:
        if erasure_active_map.get(ns, False):
            by_namespace[ns] = None
        else:
            counts = observed_counts.get(ns) or dict.fromkeys(
                NamespaceReceiptCounts.model_fields, 0
            )
            by_namespace[ns] = NamespaceReceiptCounts.model_validate(counts)

    inventory = ReceiptInventory(
        source_capture_version=source_capture_version,
        embedding_input_version=SOURCE_EMBEDDING_INPUT_VERSION,
        graphiti_receipt_schema_version=GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
        by_namespace=by_namespace,
    )
    if embedding_model is None or any(counts is None for counts in by_namespace.values()):
        return inventory, None
    coverage = Coverage(
        unit="episode",
        expected=sum(outcomes.values()),
        outcomes=outcomes,
        basis="observed_snapshot",
    )
    return inventory, coverage


def build_report_integrity_falkor(
    repo: Any,
    ns: str,
    submitted_epoch_millis: list[int] | None,
) -> dict[str, Any]:
    """FalkorDBLite equivalent of ``BuildReportQueries._integrity``."""
    gid = namespace_to_group_id(ns)
    store_params = {"ns": ns, "gid": gid, "store_only": EXTRACTION_MODE_STORE_ONLY}

    admitted_rows = repo.execute(
        """
        MATCH (t:TurnEvidence {namespace: $ns})
        OPTIONAL MATCH (q:Episodic)-[:ADMITTED_ON]->(t)
        WHERE q.valid_at IS NULL AND q.source = 'user'
          AND NOT coalesce(q.is_evidence_projection, false)
        OPTIONAL MATCH (p:Episodic)-[:ADMITTED_ON]->(t)
        WHERE coalesce(p.is_evidence_projection, false)
        WITH t,
             count(DISTINCT q) > 0 AS admitted,
             count(DISTINCT CASE WHEN q IS NOT NULL AND coalesce(q.extraction_mode, '') <> $store_only
                                 THEN q ELSE null END) > 0 AS extracted,
             count(DISTINCT p) > 0 AS projected
        RETURN sum(CASE WHEN admitted THEN 1 ELSE 0 END) AS admitted,
               sum(CASE WHEN extracted AND NOT projected THEN 1 ELSE 0 END) AS unprojected
        """,
        params=store_params,
    )
    admitted = admitted_rows[0] if admitted_rows else {"admitted": 0, "unprojected": 0}

    unfounded_rows = repo.execute(
        """
        MATCH (a {namespace: $ns})
        WHERE (a:TypedAssertion OR a:TypedEventAssertion)
        OPTIONAL MATCH (t1:TurnEvidence {namespace: $ns})-[:FOUNDS]->(a)
        OPTIONAL MATCH (t2:TurnEvidence {namespace: $ns})<-[:ADMITTED_ON]-(:Episodic)-[:GROUNDS]->(a)
        WITH a, count(t1) AS c1, count(t2) AS c2
        WHERE c1 = 0 AND c2 = 0
        RETURN count(a) AS c
        """,
        params={"ns": ns},
    )
    unfounded = int(unfounded_rows[0]["c"] or 0) if unfounded_rows else 0

    unsubmitted: int | None = None
    if submitted_epoch_millis is not None:
        epoch_set = {int(e) for e in submitted_epoch_millis}
        g_rows = repo.execute(
            "MATCH (g:Episodic {group_id: $ns}) RETURN g.valid_at AS valid_at",
            params={"ns": gid},
        )
        unsubmitted = sum(
            1
            for r in g_rows
            if r.get("valid_at") is None or _epoch_millis(r.get("valid_at")) not in epoch_set
        )

    unpaired_rows = repo.execute(
        """
        MATCH (q:Episodic {namespace: $ns})
        WHERE q.valid_at IS NULL
          AND q.processing_state = 'READY'
          AND coalesce(q.extraction_mode, '') <> $store_only
        OPTIONAL MATCH (g:Episodic {group_id: $gid})
        WHERE g.uuid = q.resolved_episode_uuid AND g.valid_at IS NOT NULL
        WITH q, collect(g.valid_at) AS gs_valid_at,
             (q.processing_substage = 'verbatim_skipped' AND q.extraction_skipped_for IS NOT NULL) AS skipped
        OPTIONAL MATCH (p:Episodic {namespace: $ns})
        WHERE skipped AND p.uuid = q.extraction_skipped_for
          AND coalesce(p.is_evidence_projection, false)
          AND p.processing_state = 'READY'
        RETURN q.reference_time AS q_ref, skipped, gs_valid_at,
               collect(p.reference_time) AS ps_ref
        """,
        params=store_params,
    )
    unpaired = 0
    for r in unpaired_rows:
        q_ep = _epoch_millis(r.get("q_ref"))
        if r.get("skipped"):
            ps_ref = r.get("ps_ref") or []
            if len(ps_ref) == 1 and q_ep is not None and _epoch_millis(ps_ref[0]) == q_ep:
                continue
            unpaired += 1
        else:
            gs_va = r.get("gs_valid_at") or []
            if len(gs_va) != 1 or q_ep is None or _epoch_millis(gs_va[0]) != q_ep:
                unpaired += 1

    cross_rows = repo.execute(
        CROSS_NAMESPACE_QUERY,
        params={"nl": ns.lower(), "gl": gid.lower()},
    )
    cross = int(cross_rows[0]["c"] or 0) if cross_rows else 0

    return {
        "user_turns_admitted": int(admitted.get("admitted") or 0),
        "admitted_turns_unprojected": int(admitted.get("unprojected") or 0),
        "assertions_unfounded": unfounded,
        "episodes_valid_at_unsubmitted": unsubmitted,
        "ready_episodes_time_unpaired": unpaired,
        "cross_namespace_links": cross,
    }
