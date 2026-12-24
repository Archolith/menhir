"""Single-memory fetch that withholds text while an erasure covers the node.

An erase marker on the node, or an active fence on its namespace, means a memory fetched by uuid
must not surface its text. The marker is written when an erase of that node starts. The row keeps its identity fields so callers can still tell the
node exists, while every other projected field is blanked. Unknown projection fields fail closed:
only the explicit keep list survives withholding, so a field added to ``MEMORY_RETURN_FIELDS``
later is hidden by default.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.cypher import MEMORY_RETURN_FIELDS, Cypher
from menhir.infrastructure.erasure_fence_cypher import (
    EPISODE_ERASURE_CLEAR,
    episode_erasure_lookup_cypher,
)
from menhir.infrastructure.graph_tx_types import GraphExecutor

__all__ = ["fetch_memory_row", "fetch_receipts_row"]

#: Row keys kept when a row is withheld; every other key stays present but becomes None.
_WITHHELD_KEEP_FIELDS: frozenset[str] = frozenset({
    "uuid",
    "labels",
    "type",
    "scope",
    "status",
    "created_at",
    "user_flagged",
    "bootstrap_scope",
    "processing_state",
    "withheld",
})


def fetch_memory_row(
    store: GraphExecutor, node_uuid: str, namespace: str | None
) -> dict[str, Any] | None:
    """Find one entity or episode, with text withheld while an erase covers it."""
    where = ["(n:Entity OR n:Episodic)", "n.uuid = $node_uuid"]
    params: dict[str, Any] = {"node_uuid": node_uuid}
    where.append(tenant_scope_cypher("n"))
    params.update(tenant_scope_params(namespace.strip() or None if namespace is not None else None))
    query = (
        Cypher()
        .match("(n)")
        .where(*where)
        .raw(episode_erasure_lookup_cypher("n"))
        .with_clause("n, _episode_marker, _episode_fence LIMIT 1")
        .return_fields(
            MEMORY_RETURN_FIELDS,
            "CASE WHEN _episode_marker IS NOT NULL THEN 'erased' "
            "WHEN _episode_fence IS NOT NULL THEN 'erase_in_progress' "
            "ELSE null END AS withheld",
        )
        .build()
    )
    rows = store.execute(query, params=params)
    if not rows:
        return None
    row = rows[0]
    if not row.get("withheld"):
        return row
    return {
        key: value if key in _WITHHELD_KEEP_FIELDS else None
        for key, value in row.items()
    }


def fetch_receipts_row(
    store: GraphExecutor, node_uuid: str, namespace: str | None
) -> dict[str, Any] | None:
    """Find one entity's receipts, with text withheld while an erase covers the node."""
    query = f"""
        MATCH (n:Entity {{uuid: $uuid}})
        WHERE {tenant_scope_cypher("n")}
        {episode_erasure_lookup_cypher("n")}
        WITH n, CASE WHEN _episode_marker IS NOT NULL THEN 'erased'
                      WHEN _episode_fence IS NOT NULL THEN 'erase_in_progress'
                      ELSE null END AS withheld LIMIT 1
        OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
          WHERE withheld IS NULL AND {tenant_scope_cypher("epi")}
        {episode_erasure_lookup_cypher("epi")}
        WITH n, withheld, epi, (epi IS NOT NULL AND {EPISODE_ERASURE_CLEAR}) AS epi_ok
        OPTIONAL MATCH (receipt:Episodic)
          WHERE epi_ok AND receipt.resolved_episode_uuid = epi.uuid
            AND {tenant_scope_cypher("receipt")}
        WITH n, withheld,
             [ e IN collect(
                 CASE WHEN epi_ok THEN
                   {{uuid: epi.uuid, source: epi.source, content: epi.content,
                    created_at: epi.created_at, episode_id: receipt.uuid}}
                 ELSE null END
               ) WHERE e IS NOT NULL ] AS episodes
        WITH n, withheld, episodes, coalesce(n['view_name'], n.name) AS name,
             [ (n)-[supported_by]->(ev:Evidence)
               WHERE type(supported_by) = $supported_by_type
               | {{kind: ev[$evidence_kind_key], ref: ev[$evidence_ref_key]}} ] AS evidence,
             [ (n)-[:ANCHORED_TO]->(st:Entity)
               WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths
        RETURN n.uuid AS uuid,
               CASE WHEN withheld IS NOT NULL THEN null ELSE name END AS name,
               CASE WHEN withheld IS NOT NULL THEN null ELSE n.view_kind END AS view_kind,
               episodes,
               CASE WHEN withheld IS NOT NULL THEN [] ELSE evidence END AS evidence,
               CASE WHEN withheld IS NOT NULL THEN [] ELSE anchor_paths END AS anchor_paths,
               withheld
    """
    params: dict[str, Any] = {
        "uuid": node_uuid,
        "supported_by_type": "SUPPORTED_BY",
        "evidence_kind_key": "kind",
        "evidence_ref_key": "ref",
        **tenant_scope_params(namespace),
    }
    rows = store.execute(query, params=params)
    return dict(rows[0]) if rows else None
