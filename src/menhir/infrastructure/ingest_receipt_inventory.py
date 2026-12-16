"""Read the retained artifact and receipt counts for an explicit snapshot scope."""

from __future__ import annotations

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.graphiti_coverage_receipt import coverage_outcome_cypher
from menhir.domain.graphiti_replay_receipt import GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION
from menhir.domain.ingest_manifest import (
    Coverage,
    NamespaceReceiptCounts,
    Outcome,
    ReceiptInventory,
)
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED
from menhir.infrastructure.episode_lifecycle import (
    QUEUE_SOURCE_CAPTURE_VERSION,
    VECTOR_RECEIPT_CURRENT_CYPHER as _VECTOR_RECEIPT_CURRENT,
    source_embedding_population_cypher,
)
from menhir.infrastructure.cypher_dialect import NEO4J
from menhir.infrastructure.erasure_fence import fence_key_cypher, marker_absent_cypher
from menhir.infrastructure.neo4j import Neo4jRepository

_POPULATION = source_embedding_population_cypher(NEO4J)


def read_receipt_inventory(
    graph: Neo4jRepository, namespaces: list[str], *, max_embedding_failures: int = 3
) -> ReceiptInventory:
    return read_snapshot_receipts(
        graph, namespaces, max_embedding_failures=max_embedding_failures
    )[0]


def read_snapshot_receipts(
    graph: Neo4jRepository,
    namespaces: list[str],
    *,
    max_embedding_failures: int,
    embedding_model: str | None = None,
) -> tuple[ReceiptInventory, Coverage | None]:
    """Read the receipt inventory and source-memory vector coverage in one statement.

    Coverage is ``None`` when an active erasure withheld any namespace, or when
    ``embedding_model`` is unresolved: a vector is complete only for the expected model.
    """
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
            // Same key mapping as the erasure fence, so counts and withholding agree.
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN open_namespaces AND {EPISODE_NOT_MARKED}
            WITH namespace, n, coalesce(size(n.content_embedding), 0) > 0 AS has_vector,
                COLLECT {{
                    MATCH (g:Episodic {{uuid: n.resolved_episode_uuid, menhir_memory_uuid: n.uuid}})
                    WITH g WHERE {fence_key_cypher("g")} = namespace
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
                count(CASE WHEN has_vector AND n.content IS NOT NULL AND {_VECTOR_RECEIPT_CURRENT}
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
        CALL (open_namespaces) {{
            MATCH (n)
            WHERE {_POPULATION.where}
            {_POPULATION.tail}
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN open_namespaces
            WITH namespace, coalesce(size(n.content_embedding), 0) > 0 AS has_vector, n
            WITH namespace, CASE
                // A vector from another model needs re-embedding, whatever its receipt says.
                WHEN has_vector AND {_VECTOR_RECEIPT_CURRENT}
                    AND coalesce(n.content_embedding_model, '') = $embedding_model
                    THEN 'complete'
                WHEN has_vector AND coalesce(n.content_embedding_model, '') <> $embedding_model
                    THEN 'stale'
                WHEN coalesce(n.source_embedding_failures, 0) >= $max_embedding_failures
                    THEN 'failed'
                // Still in the pipeline, or a vector written before receipts existed.
                WHEN NOT has_vector AND NOT n.processing_state IN ['READY', 'FAILED']
                    THEN 'unknown'
                WHEN has_vector AND n.ingest_embedding_input_version IS NULL THEN 'unknown'
                ELSE 'stale'
            END AS outcome
            WITH namespace, outcome, count(*) AS units
            RETURN collect({{namespace: namespace, outcome: outcome, units: units}})
                AS embedding_outcomes
        }}
        UNWIND scopes AS scope
        // Read committed gives no snapshot: an erasure sealed during the scans is only visible
        // now. Withhold if either read saw it. A frozen restore remains the documented input.
        WITH scope, observed, embedding_outcomes, scope.erasure_active OR EXISTS {{
            MATCH (f:EvidenceNamespaceFence {{namespace_key: scope.namespace}})
            WHERE coalesce(size(f.erasing_ops), 0) > 0
        }} AS erasure_active
        RETURN scope.namespace AS namespace, erasure_active,
               head([row IN observed WHERE row.namespace = scope.namespace | row.counts]) AS counts,
               [row IN embedding_outcomes WHERE row.namespace = scope.namespace
                | [row.outcome, row.units]] AS embedding_outcomes
        """,
        params={
            "namespaces": namespaces,
            "source_version": QUEUE_SOURCE_CAPTURE_VERSION,
            "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
            "graphiti_receipt_schema_version": GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
            "max_embedding_failures": max_embedding_failures,
            "embedding_model": embedding_model,
        },
        timeout_s=60.0,
    )
    by_namespace: dict[str, NamespaceReceiptCounts | None] = {}
    outcomes: dict[Outcome, int] = {}
    for row in rows:
        namespace = row["namespace"]
        for outcome, units in row["embedding_outcomes"] or []:
            outcomes[outcome] = outcomes.get(outcome, 0) + int(units)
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
    inventory = ReceiptInventory(
        source_capture_version=QUEUE_SOURCE_CAPTURE_VERSION,
        embedding_input_version=SOURCE_EMBEDDING_INPUT_VERSION,
        graphiti_receipt_schema_version=GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
        by_namespace={namespace: by_namespace[namespace] for namespace in namespaces},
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


def read_graphiti_coverage(
    graph: Neo4jRepository, namespaces: list[str], *, declared_version: str
) -> Coverage | None:
    """Per-episode Graphiti-stage coverage from the #469 queue-node receipt (ADR 0011 s4).

    Units are queue episodes, evidence projections included (they are extracted too). ``None``
    when an active erasure withholds any namespace, before or after the scan.
    """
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
              AND {EPISODE_NOT_ERASED}
            // Same key mapping as the erasure fence, so counts and withholding agree.
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN open_namespaces AND {EPISODE_NOT_MARKED}
            WITH namespace, {coverage_outcome_cypher("n")} AS outcome
            WITH namespace, outcome, count(*) AS units
            RETURN collect({{namespace: namespace, outcome: outcome, units: units}})
                AS graphiti_outcomes
        }}
        UNWIND scopes AS scope
        // Read committed gives no snapshot: an erasure sealed during the scan is only visible
        // now. Withhold if either read saw it. A frozen restore remains the documented input.
        WITH scope, graphiti_outcomes, scope.erasure_active OR EXISTS {{
            MATCH (f:EvidenceNamespaceFence {{namespace_key: scope.namespace}})
            WHERE coalesce(size(f.erasing_ops), 0) > 0
        }} AS erasure_active
        RETURN scope.namespace AS namespace, erasure_active,
               [row IN graphiti_outcomes WHERE row.namespace = scope.namespace
                | [row.outcome, row.units]] AS graphiti_outcomes
        """,
        params={
            "namespaces": namespaces,
            "graphiti_declared_version": declared_version,
        },
        timeout_s=60.0,
    )
    if len(rows) != len(namespaces) or {row["namespace"] for row in rows} != set(namespaces):
        raise ValueError("snapshot returned an incomplete namespace inventory")
    if any(row["erasure_active"] for row in rows):
        return None
    outcomes: dict[Outcome, int] = {}
    for row in rows:
        for outcome, units in row["graphiti_outcomes"] or []:
            outcomes[outcome] = outcomes.get(outcome, 0) + int(units)
    return Coverage(
        unit="episode",
        expected=sum(outcomes.values()),
        outcomes=outcomes,
        basis="observed_snapshot",
    )
