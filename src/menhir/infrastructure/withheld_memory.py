"""Single-memory fetch that withholds text while an erasure covers the node.

An erase marker on the node, or an active fence on its namespace, means a memory fetched by uuid
must not surface its text. The marker is written when an erase of that node starts. The row keeps its identity fields so callers can still tell the
node exists, while every other projected field is blanked. Unknown projection fields fail closed:
only the explicit keep list survives withholding, so a field added to ``MEMORY_RETURN_FIELDS``
later is hidden by default.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.cypher import MEMORY_RETURN_FIELDS, Cypher
from menhir.infrastructure.erasure_fence_cypher import (
    FENCE_LABEL,
    WITHHELD_REASON,
    episode_erasure_lookup_cypher,
    fence_idle_cypher,
    fence_key_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.scalar_read_guards import (
    scalar_assertion_erasure_gate,
    scalar_view_erasure_gate,
)
from menhir.infrastructure.view_erase_blank import scalar_view_kind_predicate

__all__ = [
    "fetch_erasure_fence_states",
    "fetch_memory_row",
    "fetch_readable_ids",
    "fetch_receipts_row",
    "withhold_row",
]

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


def withhold_row(row: Mapping[str, Any], keep: Collection[str]) -> dict[str, Any]:
    """``row`` as it may be served: when its ``withheld`` is set, only ``keep`` fields have a value.

    A field nobody listed is blanked, so one added to a projection later is hidden by default.
    """
    if not row.get("withheld"):
        return dict(row)
    return {
        key: value if key == "withheld" or key in keep else None for key, value in row.items()
    }


def fetch_readable_ids(
    store: GraphExecutor, ids: Iterable[str], *, since: Mapping[str, int] | None
) -> set[str]:
    """The ``ids`` whose text may still be served or sent on: present, unmarked, no erase running.

    For a flow that read text in one step and uses it in a later one. ``ids`` name entities, Views,
    episodes or typed assertions. An assertion is also checked on its source and its subject, a
    scalar View on its sources.

    ``since`` is ``dict(namespace_erasure_epochs())`` from before that first read. A finished erase
    can blank a row and keep its id, so an id whose namespace has erased anything since is left out
    too. Pass ``None`` only when the caller holds no text from before this call.
    """
    wanted = sorted({str(value) for value in ids if value})
    if not wanted:
        return set()
    scalar_view = scalar_view_kind_predicate("coalesce(n.view_kind, '')")
    row_gate = row_erasure_gate_cypher("n", "n")
    entity_result = f"RETURN DISTINCT n.uuid AS id, {fence_key_cypher('n')} AS key"
    statements = (
        f"MATCH (n:Entity) WHERE n.uuid IN $ids AND NOT ({scalar_view})\n{row_gate}{entity_result}",
        f"MATCH (n:Entity) WHERE n.uuid IN $ids AND {scalar_view}\n"
        f"{scalar_view_erasure_gate('n', 'n')}{entity_result}",
        f"MATCH (n:Episodic) WHERE n.uuid IN $ids\n{row_gate}{entity_result}",
        "MATCH (a:TypedAssertion) WHERE a.assertion_id IN $ids\n"
        f"{scalar_assertion_erasure_gate()}"
        f"RETURN DISTINCT a.assertion_id AS id, {fence_key_cypher('a')} AS key",
    )
    rows = [
        (str(row["id"]), str(row["key"]))
        for statement in statements
        for row in store.execute(statement, params={"ids": wanted}) or ()
    ]
    if since is None or not rows:
        return {id_ for id_, _key in rows}
    # Read after the rows: an erase that runs in between has raised the epoch by now.
    now = {
        str(fence["namespace_key"]): int(fence["erasure_epoch"])
        for fence in fetch_erasure_fence_states(store)
    }
    return {id_ for id_, key in rows if now.get(key, 0) == since.get(key, 0)}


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
            f"{WITHHELD_REASON} AS withheld",
        )
        .build()
    )
    rows = store.execute(query, params=params)
    if not rows:
        return None
    return withhold_row(rows[0], _WITHHELD_KEEP_FIELDS)


def fetch_receipts_row(
    store: GraphExecutor, node_uuid: str, namespace: str | None
) -> dict[str, Any] | None:
    """Find one entity's receipts, with text withheld while an erase covers the node."""
    scope_params = tenant_scope_params(namespace)
    query = f"""
        MATCH (n:Entity {{uuid: $uuid}})
        WHERE {tenant_scope_cypher("n")}
        {episode_erasure_lookup_cypher("n")}
        WITH n, {WITHHELD_REASON} AS withheld LIMIT 1
        // FalkorDB 6.4 empties a relationship-filtered list when another pattern list
        // follows it in the same projection, so project this list on its own first.
        WITH n, withheld,
             [ (n)-[supported_by]->(ev:Evidence)
               WHERE type(supported_by) = $supported_by_type
               | {{kind: ev[$evidence_kind_key], ref: ev[$evidence_ref_key]}} ] AS evidence
        RETURN n.uuid AS uuid,
               coalesce(n['view_name'], n.name) AS name,
               n.view_kind AS view_kind,
               evidence,
               [ (n)-[:ANCHORED_TO]->(st:Entity)
                 WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths,
               withheld
    """
    rows = store.execute(
        query,
        params={
            "uuid": node_uuid,
            "supported_by_type": "SUPPORTED_BY",
            "evidence_kind_key": "kind",
            "evidence_ref_key": "ref",
            **scope_params,
        },
    )
    if not rows:
        return None
    row = dict(rows[0])
    if row.get("withheld"):
        return {
            **row, "name": None, "view_kind": None,
            "episodes": [], "evidence": [], "anchor_paths": [],
        }
    # A separate read, because FalkorDB fails the indexed marker lookup when an OPTIONAL MATCH
    # left the episode null. An erase that starts between the two reads hides the episodes here.
    episodes = store.execute(
        f"""
        MATCH (epi:Episodic)-[:MENTIONS]->(n:Entity {{uuid: $uuid}})
        WHERE {tenant_scope_cypher("n")} AND {tenant_scope_cypher("epi")}
        {row_erasure_gate_cypher("epi", "epi")}
        OPTIONAL MATCH (receipt:Episodic)
          WHERE receipt.resolved_episode_uuid = epi.uuid AND {tenant_scope_cypher("receipt")}
        RETURN epi.uuid AS uuid, epi.source AS source, epi.content AS content,
               epi.created_at AS created_at, receipt.uuid AS episode_id
        """,
        params={"uuid": node_uuid, **scope_params},
    )
    return {**row, "episodes": [dict(episode) for episode in episodes]}


def fetch_erasure_fence_states(store: GraphExecutor) -> list[dict[str, Any]]:
    """One row per namespace fence node: its key, erasure epoch, and whether an erase is running."""
    query = f"""
        MATCH (f:{FENCE_LABEL})
        RETURN f.namespace_key AS namespace_key,
               coalesce(f.erasure_epoch, 0) AS erasure_epoch,
               NOT ({fence_idle_cypher("f")}) AS erasing
    """
    rows = store.execute(query)
    return [dict(row) for row in (rows or ())]
