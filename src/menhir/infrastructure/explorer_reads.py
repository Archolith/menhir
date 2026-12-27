"""Explorer node-detail and graph reads shared by both graph backends, gated while erased.

Same rule as ``menhir.infrastructure.withheld_memory``: a node carrying an ``ErasureMarker``, or
sitting in a namespace with an active ``EvidenceNamespaceFence``, keeps its identity fields
(``uuid``, ``labels``, ``scope``, ``created_at``) and loses every other projected field, so the
explorer can still tell the node exists without surfacing its text. An uncovered node also reads
its neighbours and mentioned episodes, each through the erasure row gates. The graph reads apply
the same row gates to the seed and every emitted node, and keep an edge only between two emitted
nodes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from menhir.domain.verbatim_skip_status import projected_field_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    episode_erasure_lookup_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.graph_tx_types import GraphExecutor

__all__ = [
    "fetch_graph_elements",
    "fetch_node_detail",
    "fetch_session_graph_elements",
    "fill_projection_errors",
]

#: Detail keys kept when a node is withheld; every other key stays present but becomes None.
_WITHHELD_KEEP_FIELDS: frozenset[str] = frozenset({"uuid", "labels", "scope", "created_at"})

#: Keys of the node detail, in the order the reads below build them.
_DETAIL_KEYS: tuple[str, ...] = (
    "uuid",
    "name",
    "labels",
    "scope",
    "session_id",
    "user_id",
    "source",
    "user_flagged",
    "freshness",
    "sharpness",
    "emotions",
    "nodes_touched",
    "edges_touched",
    "created_at",
    "last_accessed",
    "content",
    "summary",
    "neighbors",
    "episodes",
)

#: The node's own fields: the keys the node read projects, without the two relation lists.
_NODE_MAP_CYPHER = (
    "{\n"
    "                uuid: n.uuid,\n"
    "                name: coalesce(n.name, n.uuid),\n"
    "                labels: labels(n),\n"
    "                scope: n.scope,\n"
    "                session_id: n.session_id,\n"
    "                user_id: n.user_id,\n"
    "                source: n.source,\n"
    "                user_flagged: coalesce(n.user_flagged, false),\n"
    "                freshness: n.freshness,\n"
    "                sharpness: n.sharpness,\n"
    "                emotions: n.emotions,\n"
    "                nodes_touched: " + projected_field_cypher("enriched_nodes_touched", "n", "p") + ",\n"
    "                edges_touched: " + projected_field_cypher("enriched_edges_touched", "n", "p") + ",\n"
    "                created_at: toString(n.created_at),\n"
    "                last_accessed: toString(n.last_accessed),\n"
    "                content: n.content,\n"
    "                summary: n.summary\n"
    "            }"
)


def _scope_badge(scope: str | None) -> str:
    return (scope or "unknown").lower()


def _node_kind(labels: list[str]) -> str:
    if "Episodic" in labels:
        return "episode"
    if "Entity" in labels:
        return "entity"
    return (labels[0] if labels else "node").lower()


def _graph_node_class(labels: list[str], scope: str | None) -> str:
    return f"{_node_kind(labels)} {_scope_badge(scope)}"


def _elements(
    node_rows: list[dict[str, Any]], edge_rows: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Shape raw node/edge rows into the cytoscape elements payload the explorer renders.

    An edge is kept only when both endpoints were emitted as nodes, so a read that drops a node
    cannot leave a dangling edge behind.
    """
    nodes = [
        {
            "data": {
                "id": row["uuid"],
                "label": row["label"],
                "scope": row["scope"] or "unknown",
            },
            "classes": _graph_node_class(row["labels"], row["scope"]),
        }
        for row in node_rows
        if row.get("uuid")
    ]
    node_ids = {node["data"]["id"] for node in nodes}
    return {
        "nodes": nodes,
        "edges": [
            {
                "data": {
                    "id": row["uuid"]
                    or f"{row['source']}::{row['target']}::{row['rel_type']}",
                    "source": row["source"],
                    "target": row["target"],
                    "label": row["rel_type"],
                    "scope": row["scope"] or "unknown",
                }
            }
            for row in edge_rows
            if row.get("source") in node_ids and row.get("target") in node_ids
        ],
    }


def _relation_entries(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """The sliced relation list of the first row, without the entries whose uuid is null."""
    entries = rows[0].get(key) if rows else None
    return [
        dict(entry) for entry in (entries or []) if entry and entry.get("uuid") is not None
    ]


def _withheld_detail(detail: dict[str, Any], reason: str) -> dict[str, Any]:
    """The detail a covered node returns: identity kept, text None, no relations, the reason."""
    withheld = {
        key: detail.get(key) if key in _WITHHELD_KEEP_FIELDS else None
        for key in _DETAIL_KEYS
    }
    withheld["neighbors"] = []
    withheld["episodes"] = []
    withheld["withheld"] = reason
    return withheld


def _neighbors(store: GraphExecutor, node_uuid: str) -> list[dict[str, Any]]:
    """Neighbours of an uncovered node, each gated for its own erasure coverage."""
    query = (
        "MATCH (n {uuid: $uuid})-[r]-(neighbor)\n"
        + row_erasure_gate_cypher("n", "n, r, neighbor")
        + row_erasure_gate_cypher("neighbor", "r, neighbor")
        + "RETURN collect(DISTINCT {\n"
        "                uuid: neighbor.uuid,\n"
        "                name: coalesce(neighbor.name, neighbor.uuid),\n"
        "                labels: labels(neighbor),\n"
        "                scope: neighbor.scope,\n"
        "                rel_type: type(r)\n"
        "            })[0..12] AS neighbors"
    )
    return _relation_entries(store.execute(query, params={"uuid": node_uuid}), "neighbors")


def _episodes(store: GraphExecutor, node_uuid: str) -> list[dict[str, Any]]:
    """Episodes mentioning an uncovered node, each gated for its own erasure coverage."""
    query = (
        "MATCH (e:Episodic)-[:MENTIONS]-(n {uuid: $uuid})\n"
        + row_erasure_gate_cypher("n", "n, e")
        + row_erasure_gate_cypher("e", "e")
        + "RETURN collect(DISTINCT {\n"
        "                uuid: e.uuid,\n"
        "                name: coalesce(e.name, e.uuid),\n"
        "                labels: labels(e),\n"
        "                session_id: e.session_id,\n"
        "                created_at: toString(e.created_at)\n"
        "            })[0..10] AS episodes"
    )
    return _relation_entries(store.execute(query, params={"uuid": node_uuid}), "episodes")


def fill_projection_errors(
    store: GraphExecutor, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fill each row's ``skip_projection["processing_error"]`` from a gated projection read.

    Status queries leave the projection's error null because ``p`` comes from an OPTIONAL MATCH
    that is never gated, so reading the error there would leak a covered projection's text. One
    gated read fills the error for every projection uuid the rows name; a covered or missing
    projection yields None. Rows without a ``skip_projection`` run no query at all.
    """
    projections: list[dict[str, Any]] = []
    for row in rows:
        projection = row.get("skip_projection")
        if isinstance(projection, dict):
            projections.append(projection)
    if not projections:
        return rows
    uuids = [
        projection["uuid"]
        for projection in projections
        if projection.get("uuid") is not None
    ]
    found: list[dict[str, Any]] = []
    if uuids:
        query = (
            "MATCH (p:Episodic) WHERE p.uuid IN $uuids\n"
            + row_erasure_gate_cypher("p", "p")
            + "RETURN p.uuid AS uuid, p.processing_error AS processing_error"
        )
        found = store.execute(query, params={"uuids": uuids})
    errors = {row.get("uuid"): row.get("processing_error") for row in found}
    for projection in projections:
        projection["processing_error"] = errors.get(projection.get("uuid"))
    return rows


def fetch_node_detail(
    store: GraphExecutor, node_uuid: str, *, skip_lookup: Callable[..., str]
) -> dict[str, Any] | None:
    """Find one node for the explorer, with text withheld while an erase covers it.

    ``skip_lookup`` is the engine's verbatim-skip projection lookup clause: Neo4j passes
    ``skip_projection_lookup_cypher``, FalkorDB its own ``_skip_projection_lookup_cypher``.
    """
    query = (
        "MATCH (n {uuid: $uuid})\n"
        + episode_erasure_lookup_cypher("n")
        + "WITH n, CASE WHEN _episode_marker IS NOT NULL THEN 'erased' "
        "WHEN _episode_fence IS NOT NULL THEN 'erase_in_progress' ELSE null END AS withheld LIMIT 1\n"
        + skip_lookup("n", "p", carry=", withheld")
        + "\nRETURN " + _NODE_MAP_CYPHER + " AS detail, withheld AS withheld"
    )
    rows = store.execute(query, params={"uuid": node_uuid})
    if not rows:
        return None
    detail = dict(rows[0].get("detail") or {})
    reason = rows[0].get("withheld")
    if reason:
        return _withheld_detail(detail, reason)
    # A covered node is never expanded: the relations of a node being erased are not read at all.
    return {
        **detail,
        "neighbors": _neighbors(store, node_uuid),
        "episodes": _episodes(store, node_uuid),
    }


def fetch_graph_elements(
    store: GraphExecutor, node_uuid: str, depth: int
) -> dict[str, list[dict[str, Any]]]:
    """The explorer graph around ``node_uuid``, out to ``depth`` (clamped to 1..2).

    The seed and every emitted node pass the erasure row gate, so a covered node yields no nodes
    and no edges; an edge is kept only when both endpoints were emitted as nodes.
    """
    clamped_depth = max(1, min(depth, 2))
    node_query = f"""
            MATCH (seed {{uuid: $uuid}})
            {row_erasure_gate_cypher("seed", "seed")}
            OPTIONAL MATCH p=(seed)-[*1..{clamped_depth}]-(neighbor)
            WITH seed, collect(DISTINCT p) AS paths
            UNWIND CASE WHEN size(paths) = 0 THEN [null] ELSE paths END AS path
            UNWIND CASE WHEN path IS NULL THEN [seed] ELSE nodes(path) END AS node
            {row_erasure_gate_cypher("node", "node")}
            RETURN DISTINCT
                node.uuid AS uuid,
                coalesce(node.name, node.uuid) AS label,
                labels(node) AS labels,
                node.scope AS scope
    """
    edge_query = f"""
            MATCH (seed {{uuid: $uuid}})
            OPTIONAL MATCH p=(seed)-[*1..{clamped_depth}]-(neighbor)
            WITH collect(DISTINCT p) AS paths
            UNWIND CASE WHEN size(paths) = 0 THEN [null] ELSE paths END AS path
            UNWIND CASE WHEN path IS NULL THEN [] ELSE relationships(path) END AS rel
            RETURN DISTINCT
                rel.uuid AS uuid,
                type(rel) AS rel_type,
                startNode(rel).uuid AS source,
                endNode(rel).uuid AS target,
                rel.scope AS scope
    """
    node_rows = store.execute(node_query, params={"uuid": node_uuid})
    edge_rows = store.execute(edge_query, params={"uuid": node_uuid})
    return _elements(node_rows, edge_rows)


def fetch_session_graph_elements(
    store: GraphExecutor, session_id: str
) -> dict[str, list[dict[str, Any]]]:
    """The explorer graph of one session; covered nodes and their edges are dropped."""
    node_rows = store.execute(
        """
            MATCH (n)
            WHERE n.session_id = $session_id
            """
        + row_erasure_gate_cypher("n", "n")
        + """
            RETURN DISTINCT
                n.uuid AS uuid,
                coalesce(n.name, n.uuid) AS label,
                labels(n) AS labels,
                n.scope AS scope
            ORDER BY label ASC
            """,
        params={"session_id": session_id},
    )
    edge_rows = store.execute(
        """
            MATCH (a)-[r]-(b)
            WHERE a.session_id = $session_id AND b.session_id = $session_id
            RETURN DISTINCT
                r.uuid AS uuid,
                type(r) AS rel_type,
                a.uuid AS source,
                b.uuid AS target,
                r.scope AS scope
            """,
        params={"session_id": session_id},
    )
    return _elements(node_rows, edge_rows)
