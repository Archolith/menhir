"""Read-only credential scan pages, one engine-neutral query set for Neo4j and FalkorDB.

Each query pages by ``scan_key`` (the node's own identity: ``uuid`` for Entity/Episodic/Todo/
Evidence/edges, ``turn_id`` for TurnEvidence, ``artifact_uuid`` for WorkArtifact, ``assertion_id``
for TypedAssertion) so no label is skipped. Erased tombstones and nodes carrying an
:ErasureMarker are skipped; the marker is looked up under every id the erasure code keys it by.
OPTIONAL MATCH rather than NOT EXISTS because FalkorDB rejects a property reference inside the
NOT EXISTS pattern.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.cypher_dialect import NEO4J, CypherDialect

_CURSOR_PREFIX = "scan-cursor:v1:"
_SOURCE_NODE = "0:node"
_SOURCE_EVIDENCE = "1:evidence"
_SOURCE_EDGE = "2:edge"

_NOT_ERASED = "n['erased_at'] IS NULL AND coalesce(n.processing_substage, '') <> 'deleted_by_user'"

_CURSOR_FILTER = (
    "scan_key IS NOT NULL AND ("
    "scan_key > $after "
    "OR (scan_key = $after AND ($tie_all OR ($tie_after_elem AND scan_elem_id > $after_element_id)))"
    ")"
)

_RETURN = """
RETURN scan_key AS uuid, scan_elem_id AS scan_element_id, @LABELS@ AS labels, n.type AS type,
       n.kind AS kind, n.content AS content, n.summary AS summary, n.name AS name,
       n.text AS text, n.diff AS diff, n.body AS body,
       n.stated_span AS stated_span, n.subject_display AS subject_display,
       n.value AS value, n.value_json AS value_json, n.metadata AS metadata,
       n.note AS note, n.ref AS ref, n.fact AS fact
ORDER BY scan_key, scan_elem_id
LIMIT $batch
"""
_RETURN_NODE = _RETURN.replace("@LABELS@", "labels(n)")
_RETURN_EDGE = _RETURN.replace("@LABELS@", "['RELATES_TO']")  # labels() is nodes-only


def encode_scan_cursor(scan_key: str, source_kind: str, element_id: str) -> str:
    """Encode a globally unique composite cursor for secret-scan pagination."""
    return _CURSOR_PREFIX + json.dumps([scan_key, source_kind, element_id], separators=(",", ":"))


def decode_scan_cursor(after: str) -> tuple[str, str, str]:
    """Decode a composite cursor, or treat a plain string as a legacy ``scan_key`` cursor."""
    if not after or not after.startswith(_CURSOR_PREFIX):
        return after, "", ""
    payload = json.loads(after[len(_CURSOR_PREFIX):])
    if (
        not isinstance(payload, list)
        or len(payload) != 3
        or not all(isinstance(part, str) for part in payload)
    ):
        raise ValueError(f"malformed secret scan cursor: {after!r}")
    return payload[0], payload[1], payload[2]


def _build_node_scan_query(dialect: CypherDialect) -> str:
    elem_id = dialect.element_id("n")
    return f"""
MATCH (n)
WHERE (n:Entity OR n:Episodic OR n:TurnEvidence OR n:Todo OR n:WorkArtifact OR n:TypedAssertion)
  AND {_NOT_ERASED}
  AND {tenant_scope_cypher("n")}
WITH n, coalesce(n.uuid, n.artifact_uuid, n.turn_id, n.assertion_id) AS scan_key, {elem_id} AS scan_elem_id
WHERE {_CURSOR_FILTER}
OPTIONAL MATCH (m:ErasureMarker)
  WHERE m.subject_uuid IN [n.uuid, n.turn_id, n.assertion_id, n.episode_uuid, n.subject_uuid]
WITH n, scan_key, scan_elem_id, m
WHERE m IS NULL
{_RETURN_NODE}"""


def _build_evidence_scan_query(dialect: CypherDialect) -> str:
    elem_id = dialect.element_id("n")
    return f"""
MATCH (owner)-[:SUPPORTED_BY]->(n:Evidence)
WHERE owner['erased_at'] IS NULL AND coalesce(owner.processing_substage, '') <> 'deleted_by_user'
  AND {tenant_scope_cypher("owner")}
WITH DISTINCT n, owner, n.uuid AS scan_key, {elem_id} AS scan_elem_id
WHERE {_CURSOR_FILTER}
OPTIONAL MATCH (m:ErasureMarker {{subject_uuid: owner.uuid}})
WITH n, scan_key, scan_elem_id, m
WHERE m IS NULL
// One row per Evidence even when several live owners support it.
WITH DISTINCT n, scan_key, scan_elem_id
{_RETURN_NODE}"""


def _build_edge_scan_query(dialect: CypherDialect) -> str:
    elem_id = dialect.element_id("n")
    return f"""
MATCH ()-[n:RELATES_TO]->()
WHERE n.fact IS NOT NULL AND {_NOT_ERASED}
  AND {tenant_scope_cypher("n")}
WITH n, n.uuid AS scan_key, {elem_id} AS scan_elem_id
WHERE {_CURSOR_FILTER}
{_RETURN_EDGE}"""


def _build_scan_queries(dialect: CypherDialect) -> tuple[tuple[str, str], ...]:
    return (
        (_SOURCE_NODE, _build_node_scan_query(dialect)),
        (_SOURCE_EVIDENCE, _build_evidence_scan_query(dialect)),
        (_SOURCE_EDGE, _build_edge_scan_query(dialect)),
    )


#: Nodes that carry their own namespace.
NODE_SCAN_QUERY = _build_node_scan_query(NEO4J)

#: :Evidence has no namespace of its own: it belongs to the artifact that SUPPORTED_BY it.
EVIDENCE_SCAN_QUERY = _build_evidence_scan_query(NEO4J)

#: Fact text lives on :RELATES_TO edges; ``n`` is the edge so the shared RETURN applies.
EDGE_SCAN_QUERY = _build_edge_scan_query(NEO4J)

SECRET_SCAN_QUERIES = (NODE_SCAN_QUERY, EVIDENCE_SCAN_QUERY, EDGE_SCAN_QUERY)


def secret_scan_page(
    execute: Callable[..., list[dict[str, Any]]],
    namespace: str | None,
    *,
    after: str,
    limit: int,
    dialect: CypherDialect = NEO4J,
) -> list[dict[str, Any]]:
    """The next ``limit`` scannable rows after ``after``, ordered by ``(scan_key, source, element_id)``.

    Each query returns its own ``limit`` smallest records after the composite cursor, so the
    ``limit`` smallest of their union is exact even when distinct records share a ``scan_key``
    across or within query sources. ``namespace`` None or blank scans the default silo, never
    every namespace.
    """
    if limit <= 0:
        return []
    after_key, after_source, after_element_id = decode_scan_cursor(after)
    base_params = {
        "after": after_key,
        "after_element_id": after_element_id,
        **tenant_scope_params(normalize_namespace(namespace)),
        "batch": limit,
    }
    keyed_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    for source_kind, query in _build_scan_queries(dialect):
        params = {
            **base_params,
            "tie_all": bool(after_source) and source_kind > after_source,
            "tie_after_elem": bool(after_source) and source_kind == after_source,
        }
        for raw_row in execute(query, params):
            row = dict(raw_row)
            scan_key = str(row["uuid"])
            elem_id = str(row.get("scan_element_id") or "")
            row["cursor"] = encode_scan_cursor(scan_key, source_kind, elem_id)
            keyed_rows.append(((scan_key, source_kind, elem_id), row))
    keyed_rows.sort(key=lambda item: item[0])
    return [row for _, row in keyed_rows[:limit]]
