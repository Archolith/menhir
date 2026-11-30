"""Read the retained artifact and receipt counts for an explicit snapshot scope."""

from __future__ import annotations

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.graphiti_replay_receipt import GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION
from menhir.domain.ingest_manifest import NamespaceReceiptCounts, ReceiptInventory
from menhir.domain.namespace import DEFAULT_NAMESPACE
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED
from menhir.infrastructure.episode_lifecycle import QUEUE_SOURCE_CAPTURE_VERSION
from menhir.infrastructure.erasure_fence import marker_absent_cypher
from menhir.infrastructure.neo4j import Neo4jRepository


def read_receipt_inventory(
    graph: Neo4jRepository, namespaces: list[str]
) -> ReceiptInventory:
    rows = graph.execute(
        f"""
        UNWIND $namespaces AS namespace
        WITH namespace, EXISTS {{
            MATCH (f:EvidenceNamespaceFence {{namespace_key: namespace}})
            WHERE coalesce(size(f.erasing_ops), 0) > 0
        }} AS erasure_active
        WITH collect({{namespace: namespace, erasure_active: erasure_active}}) AS scopes,
             collect(CASE WHEN NOT erasure_active THEN namespace END) AS open_namespaces
        CALL (open_namespaces) {{
            MATCH (n:Episodic)
            WHERE {menhir_queue_episode_cypher()}
              AND n.uuid IS NOT NULL
              AND n.processing_state IS NOT NULL
              AND NOT coalesce(n.is_evidence_projection, false)
              AND {EPISODE_NOT_ERASED}
            WITH n, coalesce(n.namespace, n.group_id, '') AS stored_namespace
            WITH n, CASE stored_namespace WHEN '' THEN $default_namespace ELSE stored_namespace END AS namespace
            WHERE namespace IN open_namespaces AND {EPISODE_NOT_MARKED}
            WITH namespace, n, coalesce(size(n.content_embedding), 0) > 0 AS has_vector,
                COLLECT {{
                    MATCH (g:Episodic {{uuid: n.resolved_episode_uuid, menhir_memory_uuid: n.uuid}})
                    WITH g, coalesce(g.namespace, g.group_id, '') AS twin_namespace
                    WHERE (CASE twin_namespace WHEN '' THEN $default_namespace ELSE twin_namespace END) = namespace
                      AND g.erased_at IS NULL AND coalesce(g.processing_substage, '') <> 'deleted_by_user'
                      AND {marker_absent_cypher("g")}
                      AND g.ingest_graphiti_receipt_schema_version = $graphiti_receipt_schema_version
                    RETURN g.ingest_graphiti_replay_outcome
                    LIMIT 2
                }} AS graphiti_captures
            WITH namespace, count(n) AS queue_episodes,
                count(CASE WHEN n.processing_state = 'READY' THEN 1 END) AS ready_episodes,
                count(CASE WHEN n.processing_state = 'FAILED' THEN 1 END) AS failed_episodes,
                count(CASE WHEN n.content IS NOT NULL AND n.ingest_source_capture_version = $source_version
                           THEN 1 END) AS queue_source_receipts,
                count(CASE WHEN has_vector THEN 1 END) AS source_memory_vectors,
                count(CASE WHEN has_vector AND n.content IS NOT NULL
                            AND n.ingest_embedding_input_version = $embedding_version
                            AND toStringOrNull(n.ingest_embedding_input_sha256) =~ '^[0-9a-f]{{64}}$'
                            // Required because a pre-receipt writer can replace the vector
                            // and leave the old receipt in place.
                            AND n.ingest_embedding_input_at IS NOT NULL
                            AND n.ingest_embedding_input_at = n.content_embedding_at
                           THEN 1 END) AS source_memory_vector_receipts,
                count(CASE WHEN graphiti_captures = ['unavailable'] THEN 1 END) AS graphiti_replay_unavailable,
                count(CASE WHEN graphiti_captures = ['failed'] THEN 1 END) AS graphiti_replay_failed
            RETURN collect({{
                namespace: namespace, counts: {{
                    queue_episodes: queue_episodes, ready_episodes: ready_episodes,
                    failed_episodes: failed_episodes, queue_source_receipts: queue_source_receipts,
                    source_memory_vectors: source_memory_vectors,
                    source_memory_vector_receipts: source_memory_vector_receipts,
                    graphiti_replay_unavailable: graphiti_replay_unavailable,
                    graphiti_replay_failed: graphiti_replay_failed
                }}
            }}) AS observed
        }}
        UNWIND scopes AS scope
        RETURN scope.namespace AS namespace, scope.erasure_active AS erasure_active,
               head([row IN observed WHERE row.namespace = scope.namespace | row.counts]) AS counts
        """,
        params={
            "namespaces": namespaces,
            "default_namespace": DEFAULT_NAMESPACE,
            "source_version": QUEUE_SOURCE_CAPTURE_VERSION,
            "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            "graphiti_receipt_schema_version": GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
        },
        timeout_s=60.0,
        safe_to_reexecute=True,
    )
    by_namespace: dict[str, NamespaceReceiptCounts | None] = {}
    for row in rows:
        namespace = row["namespace"]
        counts = row["counts"]
        if counts is None:
            counts = dict.fromkeys(NamespaceReceiptCounts.model_fields, 0)
        by_namespace[namespace] = (
            None
            if row["erasure_active"]
            else NamespaceReceiptCounts.model_validate(counts)
        )
    if len(rows) != len(namespaces) or set(by_namespace) != set(namespaces):
        raise ValueError("snapshot returned an incomplete namespace inventory")
    return ReceiptInventory(
        source_capture_version=QUEUE_SOURCE_CAPTURE_VERSION,
        embedding_input_version=SOURCE_EMBEDDING_INPUT_VERSION,
        graphiti_receipt_schema_version=GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
        by_namespace={namespace: by_namespace[namespace] for namespace in namespaces},
    )
