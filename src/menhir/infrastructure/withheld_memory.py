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
from menhir.infrastructure.erasure_fence_cypher import episode_erasure_lookup_cypher
from menhir.infrastructure.graph_tx_types import GraphExecutor

__all__ = ["fetch_memory_row"]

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
