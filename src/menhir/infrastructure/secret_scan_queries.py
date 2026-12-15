"""Read-only credential scan pages, one engine-neutral query set for Neo4j and FalkorDB.

Each query pages by ``scan_key`` (the node's own identity: ``uuid`` for Entity/Episodic/Todo/
Evidence/edges, ``turn_id`` for TurnEvidence, ``artifact_uuid`` for WorkArtifact, ``assertion_id``
for TypedAssertion) so no label is skipped. Erased tombstones and nodes carrying an
:ErasureMarker are skipped; the marker is looked up under every id the erasure code keys it by.
OPTIONAL MATCH rather than NOT EXISTS because FalkorDB rejects a property reference inside the
NOT EXISTS pattern.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params

_NOT_ERASED = "n['erased_at'] IS NULL AND coalesce(n.processing_substage, '') <> 'deleted_by_user'"

_RETURN = """
RETURN scan_key AS uuid, @LABELS@ AS labels, n.type AS type,
       n.content AS content, n.summary AS summary, n.name AS name,
       n.text AS text, n.diff AS diff, n.body AS body,
       n.stated_span AS stated_span, n.subject_display AS subject_display,
       n.value AS value, n.value_json AS value_json, n.metadata AS metadata,
       n.note AS note, n.ref AS ref, n.fact AS fact
ORDER BY scan_key
LIMIT $batch
"""
_RETURN_NODE = _RETURN.replace("@LABELS@", "labels(n)")
_RETURN_EDGE = _RETURN.replace("@LABELS@", "['RELATES_TO']")  # labels() is nodes-only

#: Nodes that carry their own namespace.
NODE_SCAN_QUERY = f"""
MATCH (n)
WHERE (n:Entity OR n:Episodic OR n:TurnEvidence OR n:Todo OR n:WorkArtifact OR n:TypedAssertion)
  AND {_NOT_ERASED}
  AND {tenant_scope_cypher("n")}
WITH n, coalesce(n.uuid, n.artifact_uuid, n.turn_id, n.assertion_id) AS scan_key
WHERE scan_key IS NOT NULL AND scan_key > $after
OPTIONAL MATCH (m:ErasureMarker)
  WHERE m.subject_uuid IN [n.uuid, n.turn_id, n.assertion_id, n.episode_uuid, n.subject_uuid]
WITH n, scan_key, m
WHERE m IS NULL
{_RETURN_NODE}"""

#: :Evidence has no namespace of its own: it belongs to the artifact that SUPPORTED_BY it.
EVIDENCE_SCAN_QUERY = f"""
MATCH (owner)-[:SUPPORTED_BY]->(n:Evidence)
WHERE owner['erased_at'] IS NULL AND coalesce(owner.processing_substage, '') <> 'deleted_by_user'
  AND {tenant_scope_cypher("owner")}
WITH DISTINCT n, owner, n.uuid AS scan_key
WHERE scan_key IS NOT NULL AND scan_key > $after
OPTIONAL MATCH (m:ErasureMarker {{subject_uuid: owner.uuid}})
WITH n, scan_key, m
WHERE m IS NULL
// One row per Evidence even when several live owners support it.
WITH DISTINCT n, scan_key
{_RETURN_NODE}"""

#: Fact text lives on :RELATES_TO edges; ``n`` is the edge so the shared RETURN applies.
EDGE_SCAN_QUERY = f"""
MATCH ()-[n:RELATES_TO]->()
WHERE n.fact IS NOT NULL AND {_NOT_ERASED}
  AND {tenant_scope_cypher("n")}
WITH n, n.uuid AS scan_key
WHERE scan_key IS NOT NULL AND scan_key > $after
{_RETURN_EDGE}"""

SECRET_SCAN_QUERIES = (NODE_SCAN_QUERY, EVIDENCE_SCAN_QUERY, EDGE_SCAN_QUERY)


def secret_scan_page(
    execute: Callable[..., list[dict[str, Any]]], namespace: str | None, *, after: str, limit: int
) -> list[dict[str, Any]]:
    """The next ``limit`` scannable rows with key > ``after``, ascending, merged across queries.

    Each query returns its own ``limit`` smallest keys, so the ``limit`` smallest of their union
    is exact. ``namespace`` None or blank scans the default silo, never every namespace.
    """
    params = {
        "after": after,
        **tenant_scope_params(normalize_namespace(namespace)),
        "batch": limit,
    }
    rows: list[dict[str, Any]] = []
    for query in SECRET_SCAN_QUERIES:
        rows.extend(execute(query, params))
    rows.sort(key=lambda row: str(row["uuid"]))
    return rows[:limit]
