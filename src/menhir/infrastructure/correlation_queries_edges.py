"""Related-to edge creation.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend


class CorrelationEdgeMixin:
    """Related-to edge creation."""

    def _graph_backend(self) -> GraphBackend:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return getattr(self, "_backend", None) or build_graph_backend(self._neo4j)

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
        return self._graph_backend().create_related_to_edge(
            source_uuid,
            target_uuid,
            similarity=similarity,
            source=source,
            write_namespace=write_namespace,
        )
