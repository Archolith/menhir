"""Part of MemoryQueryRepository: Recorded-time timeline reads over visible episodes.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.namespace import (
    namespace_spellings,
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_params,
    tenant_scope_prefilter_cypher,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher, memory_retired_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import NEO4J
from menhir.infrastructure.memory_queries_core import MemoryQueryBase
from menhir.infrastructure.timeline_read_guards import (
    timeline_anchor_prefix_cypher,
    timeline_page_admission_cypher,
    timeline_return_cypher,
    timeline_subject_where_cypher,
)
from menhir.infrastructure.vector_indexes import (
    VectorIndexSpec,
    ann_call,
    index_backed_rows_sync,
)


def _episode_retired(variable: str) -> str:
    return memory_retired_cypher(
        variable, protection_checked_by_caller=True, native=False,
    )


class MemoryTimelineMixin(MemoryQueryBase):
    """Recorded-time timeline reads over visible episodes."""

    def _index_backed(
        self,
        spec: VectorIndexSpec,
        var: str,
        where: list[str],
        tail: str,
        params: dict[str, Any],
        query_vector: list[float],
        limit: int,
    ) -> list[dict[str, Any]] | None:
        """Run ``WHERE where`` + ``tail`` over vector-index candidates only, in place of the
        caller's ``MATCH`` scan (the index covers exactly that label and property).

        None means scan: no catalog, no usable index, or the candidates could not be shown complete."""
        if self._vector_catalog is None or self._dialect.native:
            return None
        hydrate_query = f"{ann_call(spec, var)} WITH {var} WHERE {' AND '.join(where)} " + tail

        def hydrate(index_name: str, k: int) -> list[dict[str, Any]]:
            return self.neo4j.execute(hydrate_query, params={**params, "index_name": index_name, "k": k})

        return index_backed_rows_sync(
            execute=lambda query, query_params: self.neo4j.execute(query, params=query_params),
            catalog=self._vector_catalog,
            spec=spec,
            vector=query_vector,
            limit=limit,
            hydrate=hydrate,
            score_key="cosine",
        )

    # --- Timeline navigation (recall_timeline, read-only) --------------------

    def _timeline_episode_where(
        self, *, namespace: str | None, params: dict[str, Any]
    ) -> list[str]:
        """The exact visible-episode predicates of `search_episode_embeddings`, minus
        the embedding ones, plus the `valid_at` requirement of the total order (A1/A2).

        Shared by `timeline_page` and `timeline_anchor` so the two can never drift.
        Tenancy goes through the shared helpers only: `tenant_scope_prefilter_cypher`
        FIRST when the namespace is scoped (same `namespace_spellings` check as #171),
        `tenant_scope_cypher` always. No namespace/group_id comparison is spelled here.
        """
        # Timeline reads Graphiti's resolved :Episodic nodes (they carry valid_at, MENTIONS and the
        # fact edges' `episodes` ids); Menhir's queue node carries reference_time, not valid_at, so
        # `valid_at IS NOT NULL` selects one node per memory. processing_state is only guaranteed on
        # the queue node, so it is NOT required here; explicit FAILED is still excluded.
        where = [
            "n.valid_at IS NOT NULL",
            "coalesce(n.processing_state, '') <> 'FAILED'",
            non_structural_memory_cypher("n"),
            # Timelines are historical: retired memories stay, labelled (memory_retired).
            default_recall_visibility_cypher("n", include_retired=True, native=False),
            entity_not_withheld_cypher("n"),
        ]
        params.update(tenant_scope_params(namespace))
        params.update(same_memory_scope_params())
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(verified_memory_scope_cypher("n"))
        return where

    @staticmethod
    def _timeline_match(subject_uuid: str | None) -> str:
        """MENTIONS join when a subject thread is requested, plain episodes otherwise (A3)."""
        if subject_uuid:
            return "(s:Entity {uuid:$subject_uuid})<-[:MENTIONS]-(n:Episodic)"
        return "(n:Episodic)"

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).timeline_page(
            namespace=namespace,
            subject_uuid=subject_uuid,
            after=after,
            before=before,
            window_from=window_from,
            window_to=window_to,
            limit=limit,
        )

    def _timeline_page_neo4j(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """One page of the recorded-time total order over visible episodes (A1/A3).

        Order key is `(n.valid_at, coalesce(n.created_at, epoch), n.uuid)`; only
        episodes with a non-null `valid_at` take part. `after`/`before` are exclusive
        cursor keys `(valid_at_iso, created_at_iso, uuid)`; `before` queries DESC with
        LIMIT and the returned rows are reversed so the caller always receives ASC.
        Read-only: never touches `last_accessed`.
        """
        safe_limit = max(1, min(int(limit), 50))
        params: dict[str, Any] = {
            "limit": safe_limit,
            "epoch": "1970-01-01T00:00:00Z",
            "subject_uuid": subject_uuid,
        }
        where = self._timeline_episode_where(namespace=namespace, params=params)
        if subject_uuid:
            where.extend((
                non_derived_view_cypher("s"), timeline_subject_where_cypher(NEO4J),
            ))
        if after is not None:
            where.append(
                "(n.valid_at > datetime($after_valid_at) "
                "OR (n.valid_at = datetime($after_valid_at) AND "
                "(coalesce(n.created_at, datetime($epoch)) > "
                "coalesce(datetime($after_created_at), datetime($epoch)) OR "
                "(coalesce(n.created_at, datetime($epoch)) = "
                "coalesce(datetime($after_created_at), datetime($epoch)) AND "
                "n.uuid > $after_uuid))))"
            )
            params["after_valid_at"] = after[0]
            params["after_created_at"] = after[1]
            params["after_uuid"] = after[2]
        if before is not None:
            where.append(
                "(n.valid_at < datetime($before_valid_at) "
                "OR (n.valid_at = datetime($before_valid_at) AND "
                "(coalesce(n.created_at, datetime($epoch)) < "
                "coalesce(datetime($before_created_at), datetime($epoch)) OR "
                "(coalesce(n.created_at, datetime($epoch)) = "
                "coalesce(datetime($before_created_at), datetime($epoch)) AND "
                "n.uuid < $before_uuid))))"
            )
            params["before_valid_at"] = before[0]
            params["before_created_at"] = before[1]
            params["before_uuid"] = before[2]
        if window_from is not None:
            where.append("n.valid_at >= datetime($window_from)")
            params["window_from"] = window_from
        if window_to is not None:
            where.append("n.valid_at <= datetime($window_to)")
            params["window_to"] = window_to
        desc = before is not None
        direction = "DESC" if desc else "ASC"
        query = f"""
            MATCH {self._timeline_match(subject_uuid)}
            WHERE {" AND ".join(where)}
            {timeline_page_admission_cypher(NEO4J, subject=bool(subject_uuid), retired_cypher=_episode_retired)}
            RETURN {timeline_return_cypher(_episode_retired)}
            ORDER BY n.valid_at {direction},
                     coalesce(n.created_at, datetime($epoch)) {direction},
                     n.uuid {direction}
            LIMIT $limit
        """
        rows = self.neo4j.execute(query, params=params)
        if desc:
            rows.reverse()
        return rows

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).timeline_anchor(
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
        )

    def _timeline_anchor_neo4j(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """The anchor episode for `around` navigation, only if it is visible (A3).

        `uuid` may be the Graphiti episode uuid or the memory's receipt uuid (Menhir's
        queue node, which is what add_memory, recall_history and the source-memory
        search return). A receipt uuid resolves through `resolved_episode_uuid` only
        when that queue node is itself visible, non-FAILED and in the caller's silo.

        Applies exactly the A2 predicates (and the MENTIONS join when a subject thread
        is requested), so a hidden or foreign episode is indistinguishable from a
        nonexistent one. Read-only.
        """
        params: dict[str, Any] = {
            "anchor_uuid": uuid,
            "epoch": "1970-01-01T00:00:00Z",
            "subject_uuid": subject_uuid,
        }
        where = self._timeline_episode_where(namespace=namespace, params=params)
        if subject_uuid:
            where.extend((
                non_derived_view_cypher("s"), timeline_subject_where_cypher(NEO4J),
            ))
        where.append("n.uuid = target_uuid")
        where.append(
            f"(a.resolved_episode_uuid IS NULL OR {same_memory_scope_cypher('a', 'n', dialect=NEO4J)})"
        )
        query = f"""
            {timeline_anchor_prefix_cypher()}
            MATCH {self._timeline_match(subject_uuid)}
            WHERE {" AND ".join(where)}
            {timeline_page_admission_cypher(NEO4J, subject=bool(subject_uuid), retired_cypher=_episode_retired)}
            RETURN {timeline_return_cypher(_episode_retired)}
            LIMIT 1
        """
        rows = self.neo4j.execute(query, params=params)
        return rows[0] if rows else None

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, Any]]]:
        """RELATES_TO facts attached to the page's episodes, grouped per episode (A3).

        Tenancy on the fact edge goes through `tenant_scope_cypher("r")` only. Bounded:
        at most 50 episodes (clamped here) and 20 facts per episode, ordered by
        `r.valid_at`. Read-only.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).timeline_facts(
            episode_uuids=episode_uuids, namespace=namespace
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Resolve a subject thread anchor: an entity uuid or an exact case-insensitive
        name among visible non-View `:Entity` nodes in scope (A3).

        Returns up to 5 `{uuid, name}` candidates; the caller decides between unique,
        ambiguous, and unknown. Read-only.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).resolve_timeline_subject(
            subject=subject, namespace=namespace
        )
