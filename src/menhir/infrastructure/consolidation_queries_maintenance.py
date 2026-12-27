"""Graph maintenance delegates: edge counts and edge-fact weights.

Part of ConsolidationRepository; composed by menhir.infrastructure.consolidation_queries.
"""

from __future__ import annotations

from menhir.domain.namespace import (
    adjacency_write_scope_cypher,
    same_memory_scope_params,
    tenant_scope_params,
)
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.base.graph_writes import write_edge_facts
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.publish_fence import ClaimFence, GateFence


class MaintenanceMixin:
    """Graph maintenance delegates: edge counts and edge-fact weights."""

    # -------------------------------------------------------------------------
    # Graph maintenance
    # -------------------------------------------------------------------------

    def sync_edge_counts(self) -> int:
        """Bulk recount entity edge_count values from the current graph.

        Excludes ANCHORED_TO edges so structural cross-links don't inflate
        decay-protection thresholds.

        Scaling note: this touches every Entity node in a single transaction.
        Fine for personal-scale graphs (hundreds to low thousands of nodes).
        If the graph reaches tens of thousands of densely-connected entities,
        consider migrating to CALL {} IN TRANSACTIONS for batched writes.
        """

        rows = self.neo4j.execute(
            """
            MATCH (n:Entity)
            OPTIONAL MATCH (n)-[r]-()
            WHERE NOT type(r) = 'ANCHORED_TO'
            WITH n, count(DISTINCT r) AS edge_count
            SET n.edge_count = edge_count
            RETURN count(n) AS synced
            """,
        )
        return int(rows[0].get("synced", 0)) if rows else 0

    #: DIRECTED on purpose, and it is a bug fix rather than a style choice.
    #:
    #: This match was `()-[r]-()`, which yields every relationship TWICE -- once per direction --
    #: so the SET ran twice and each call raised the weight by 0.2 against a documented "+0.1 per
    #: traversal", reaching the 5.0 cap in half the traversals the ratchet was designed for.
    #: Confirmed by execution against Neo4j 5, not by reading: weight 1.0 -> 1.2 and
    #: `count(r)` -> 2. `test_edge_weight_cap_contract` could not catch it because it greps this
    #: source for the string "0.1" rather than running the query. `()-[r]->()` matches each
    #: relationship exactly once, so it fixes the rate and halves the scan.
    #:
    #: TYPED, with `adjacency_edge_pattern()`: the same list `fetch_adjacency_pairs` emits for
    #: `edge_index`, so recall reinforces exactly the edges it ranked. See CF-247.
    def increment_edge_weight(self, edge_uuid: str) -> bool:
        """Increment traversal weight for an edge while capping at the v1 max."""

        rows = self.neo4j.execute(
            f"""
            MATCH ()-[r:{adjacency_edge_pattern()}]->()
            WHERE r.uuid = $edge_uuid
            SET r.weight = CASE
                    WHEN coalesce(toFloat(r.weight), 1.0) + 0.1 < 5.0
                    THEN coalesce(toFloat(r.weight), 1.0) + 0.1
                    ELSE 5.0
                END,
                r.last_traversed = datetime()
            RETURN count(r) AS edges_updated
            """,
            params={"edge_uuid": edge_uuid},
        )
        return bool(rows and int(rows[0].get("edges_updated", 0)) > 0)

    def increment_edge_weights(self, edge_uuids: list[str], *, namespace: str | None = None) -> int:
        """Ratchet many edges in ONE round trip. Returns the number of edges updated.

        With a ``namespace``, only edges that scope could have read are updated
        (``adjacency_write_scope_cypher``); ``None`` updates every listed edge.

        CF-75's recall path called `increment_edge_weight` once per traversed edge, serially, and
        each of those calls is an all-relationship scan. The cost was therefore N scans of the
        whole relationship store: 3,150,400 dbHits for 50 edges on a 21k-edge graph, growing with
        BOTH the result size and the graph. One `IN` collapses that to a single scan (42,100),
        because the scan is per-query, not per-uuid.
        """
        if not edge_uuids:
            return 0
        start = end = scope = ""
        params: dict[str, object] = {"edge_uuids": list(dict.fromkeys(edge_uuids))}
        if namespace is not None:
            start, end = "a", "b"
            scope = f"AND {adjacency_write_scope_cypher(dialect=dialect_for(self.neo4j))}"
            params.update(tenant_scope_params(namespace))
            params.update(same_memory_scope_params())
        rows = self.neo4j.execute(
            f"""
            MATCH ({start})-[r:{adjacency_edge_pattern()}]->({end})
            WHERE r.uuid IN $edge_uuids {scope}
            SET r.weight = CASE
                    WHEN coalesce(toFloat(r.weight), 1.0) + 0.1 < 5.0
                    THEN coalesce(toFloat(r.weight), 1.0) + 0.1
                    ELSE 5.0
                END,
                r.last_traversed = datetime()
            RETURN count(r) AS edges_updated
            """,
            params=params,
        )
        return int(rows[0].get("edges_updated", 0)) if rows else 0

    def update_edge_facts(
        self,
        updates: list[dict[str, str]],
        *,
        claim: ClaimFence | None = None,
        gate: GateFence | None = None,
    ) -> int:
        """Bulk-update edge facts and provenance. Returns count updated.

        DIRECTED, for the same reason `increment_edge_weight` above is (CF-75). An anonymous
        undirected match yields every relationship twice -- once per assignment of its two free
        endpoints -- so this returned exactly double the number of edges it had updated. The `SET`
        is idempotent, so no fact was ever corrupted by the second visit; the count was wrong and
        the scan did twice the work it needed to. Confirmed by execution, 2 reported against 1
        real edge, not by reading. CF-250.

        This is the instance the CF-75 fix missed: the hazard was written up 70 lines above, in
        this same file, while its sibling kept the defect. Anchored patterns like `(n)-[r]-(peer)`
        do NOT have this problem -- one endpoint is bound, so each incident relationship is
        yielded once -- which is why every other undirected match in the codebase is fine.
        """
        return write_edge_facts(self.neo4j, updates, claim=claim, gate=gate)
