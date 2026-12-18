"""Related-to edge creation.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from menhir.domain.namespace import edge_create_namespace_cypher, edge_create_scope_params
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.falkor import FalkorLiteRepository

class CorrelationEdgeMixin:
    """Related-to edge creation."""

    def create_related_to_edge(
        self,
        source_uuid: str,
        target_uuid: str,
        *,
        similarity: float,
        source: str = "correlation-detected",
        write_namespace: str | None = None,
    ) -> bool:
        """Create a RELATES_TO edge between two entities if none exists, in either direction.

        Only correlation edges (``type = 'correlation'``, the marker every edge this method has
        ever created carries) count. Graphiti fact edges are RELATES_TO too; one between the pair
        is neither an existing correlation edge nor ever modified here.

        Returns True only when this call CREATED the edge (#871). An existing correlation edge
        between the pair, whichever way it points, is updated in place (similarity and weight only
        rise, last_traversed is touched) and returns False, so a re-check never counts a new edge.
        False also when either entity is missing or the two are in different tenants, which this
        refuses: the candidate search is scoped by group_id, and an entity whose namespace
        disagrees with its group can still pair across tenants.

        An explicit write scope that agrees with both owners is stamped on new edges only.
        Retrying a pre-existing edge never claims it for scoped recall.

        A new edge always points from the lower uuid to the higher, so checking the pair the
        other way round matches it instead of creating a reverse edge. Both nodes are write-locked
        (lower uuid first, so two callers cannot deadlock) before the existence check, which makes
        check-then-create atomic: a concurrent call on the same pair waits, then sees the edge.
        """
        low_uuid, high_uuid = sorted((str(source_uuid), str(target_uuid)))
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            create_related_to_edge_falkor,
        )

        if isinstance(self._neo4j, FalkorLiteRepository):
            return create_related_to_edge_falkor(
                self._neo4j, source_uuid, target_uuid, similarity=similarity, source=source,
                write_namespace=write_namespace,
            )
        rows = self._neo4j.execute(
            """
            MATCH (a:Entity {uuid: $low_uuid})
            MATCH (b:Entity {uuid: $high_uuid})
            WHERE __SAME_TENANT__
            SET a._correlation_lock = true, b._correlation_lock = true
            REMOVE a._correlation_lock, b._correlation_lock
            WITH a, b, [(a)-[e:RELATES_TO]-(b) WHERE e.type = 'correlation' | e] AS existing
            FOREACH (e IN existing |
                SET e.similarity = CASE
                        WHEN $similarity > e.similarity THEN $similarity
                        ELSE e.similarity
                    END,
                    e.weight = CASE
                        WHEN $similarity > e.weight THEN $similarity
                        ELSE e.weight
                    END,
                    e.last_traversed = datetime()
            )
            WITH a, b, existing
            WHERE size(existing) = 0
            MERGE (a)-[r:RELATES_TO {type: 'correlation'}]->(b)
            ON CREATE SET
                r.similarity = $similarity,
                r.source = $source,
                r.scope = 'PERSISTENT',
                r.weight = $similarity,
                r.created_at = datetime(),
                r.last_traversed = datetime(),
                r.namespace = __EDGE_WRITE_SCOPE__
            RETURN r.type AS edge_type
            """.replace(
                "__SAME_TENANT__", same_tenant_cypher("a", "b"),
            ).replace("__EDGE_WRITE_SCOPE__", edge_create_namespace_cypher("a", "b")),
            params={
                "low_uuid": low_uuid,
                "high_uuid": high_uuid,
                "similarity": similarity,
                "source": source,
                **edge_create_scope_params(write_namespace),
            },
        )
        return bool(rows)
