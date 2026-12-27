"""Part of MemoryQueryRepository: Episode embedding search and session-neighbor reads.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from menhir.domain.namespace import (
    namespace_spellings,
    same_memory_scope_cypher,
    same_memory_scope_params,
    verified_memory_scope_cypher,
    tenant_scope_params,
    tenant_scope_prefilter_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.temporal import iso8601_sort_key
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.base.graph_reads import entity_not_tombstoned_cypher
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect
from menhir.infrastructure.erasure_fence_cypher import episode_erasure_filter_cypher
from menhir.infrastructure.vector_indexes import EPISODIC_CONTENT_EMBEDDING
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    non_derived_view_cypher,
)
from menhir.services.embedding_identity import LEGACY_EMBEDDING_MODELS
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


class EpisodeEmbeddingSearchMixin(MemoryQueryBase):
    """Episode embedding search and session-neighbor reads."""

    # --- Recall scoring helpers ---------------------------------------------

    def search_episode_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Sequence[str] | None = None,
        include_retired: bool = False,
    ) -> list[dict[str, object]]:
        """Cosine hits over Menhir `:Episodic` content embeddings (source-memory lane)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).search_episode_embeddings(
            query_vector,
            limit=limit,
            namespace=namespace,
            model=model,
            subject_uuid=subject_uuid,
            resolved_only=resolved_only,
            sources=sources,
            include_retired=include_retired,
            vector_catalog=self._vector_catalog,
        )

    @staticmethod
    def _append_resolved_episode_filter(
        *,
        where: list[str],
        params: dict[str, Any],
        evidence_lookup: str,
        namespace: str | None,
        subject_uuid: str | None,
        include_retired: bool,
        native: bool,
    ) -> str:
        # The resolved episode must itself be one `timeline_anchor` could return (same
        # shared predicates), so hidden/FAILED/foreign episodes do not use up LIMIT slots.
        # A FAILED receipt never anchors either, even with a resolved episode (#662).
        where.append("n.processing_state <> 'FAILED'")
        episode_pattern = "(g:Episodic)"
        if subject_uuid is not None:
            episode_pattern = "(:Entity {uuid:$subject_uuid})<-[:MENTIONS]-(g:Episodic)"
            params["subject_uuid"] = subject_uuid
        # Same prefilter as `_timeline_episode_where`, so a hit here is one it can anchor.
        prefilter = (
            [tenant_scope_prefilter_cypher("g")]
            if namespace_spellings(namespace) is not None else []
        )
        # Resolved Graphiti :Episodic twins are never materialized Views; enforce that
        # invariant explicitly on both backends alongside the shared visibility policy.
        g_visibility = default_recall_visibility_cypher(
            "g",
            include_retired=include_retired,
            incoming_evidence="[]" if native else None,
            mentioning_episodes="[]" if native else None,
            protection_checked_by_caller=native,
            native=native,
        )
        resolved_predicates = " AND ".join([
            *prefilter,
            "g.valid_at IS NOT NULL",
            f"({non_derived_view_cypher('g')})",
            "coalesce(g.processing_state, '') <> 'FAILED'",
            non_structural_memory_cypher("g"),
            g_visibility,
            verified_memory_scope_cypher("g"),
            same_memory_scope_cypher("n", "g", dialect=FALKOR if native else NEO4J),
            entity_not_tombstoned_cypher("g"),
        ])
        # Aggregate even when the matching twin is absent or withheld, so a missing
        # twin cannot remove an unrelated row or occupy a slot in the bounded search.
        return (
            evidence_lookup
            + f" CALL {{ WITH n MATCH {episode_pattern} "
            f"WHERE g.uuid = n.resolved_episode_uuid AND {resolved_predicates} "
            f"{episode_erasure_filter_cypher('g')} "
            "RETURN count(g) > 0 AS _has_resolved }"
        )

    @staticmethod
    def _finalize_native_episode_lookup(
        *,
        where: list[str],
        evidence_lookup: str,
        include_retired: bool,
        require_resolved: bool,
    ) -> str:
        vis = default_recall_visibility_cypher(
            "n", include_retired=include_retired, incoming_evidence="view_evidence", native=True
        )
        if vis in where:
            where.remove(vis)
        extra_vars: list[str] = []
        extra_checks = ["_vis"]
        if include_retired:
            extra_vars.append("_rt_retired")
        if require_resolved:
            extra_vars.append("_has_resolved")
            extra_checks.append("_has_resolved")
        extra_with = (", " + ", ".join(extra_vars)) if extra_vars else ""
        return (
            evidence_lookup
            + f" WITH n{extra_with}, ({vis}) AS _vis WHERE {' AND '.join(extra_checks)}"
        )

    @staticmethod
    def _episode_retired_lookup(
        *, evidence_lookup: str, include_retired: bool, native: bool
    ) -> tuple[str, str]:
        if include_retired:
            same_owner = same_memory_scope_cypher("n", "_rt", dialect=FALKOR if native else NEO4J)
            evidence_lookup += (
                " CALL { WITH n MATCH (_rt:Episodic) "
                "WHERE _rt.uuid = n.resolved_episode_uuid AND coalesce(_rt.memory_retired, false) "
                f"AND {same_owner} AND {entity_not_tombstoned_cypher('_rt')} "
                f"{episode_erasure_filter_cypher('_rt')} "
                "RETURN count(_rt) > 0 AS _rt_retired }"
            )
            return evidence_lookup, "(coalesce(n.memory_retired, false) OR _rt_retired)"
        return evidence_lookup, "coalesce(n.memory_retired, false)"

    def _episode_embedding_join_filters(
        self,
        *,
        where: list[str],
        params: dict[str, Any],
        namespace: str | None,
        subject_uuid: str | None,
        resolved_only: bool,
        include_retired: bool,
        dialect: CypherDialect,
    ) -> tuple[str, str]:
        """Build the post-match fence and optional joins shared by scan and ANN hydration."""
        native = dialect.native
        evidence_lookup = episode_erasure_filter_cypher("n")
        if native:
            evidence_lookup += (
                " CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) "
                "RETURN collect(e) AS view_evidence }"
            )
        # History alone needs a retired label; ordinary source recall stays index-backed.
        evidence_lookup, retired_label = self._episode_retired_lookup(
            evidence_lookup=evidence_lookup, include_retired=include_retired, native=native,
        )
        needs_resolved = resolved_only or subject_uuid is not None
        if include_retired or needs_resolved:
            params.update(same_memory_scope_params())
        if needs_resolved:
            evidence_lookup = self._append_resolved_episode_filter(
                where=where, params=params, evidence_lookup=evidence_lookup,
                namespace=namespace, subject_uuid=subject_uuid,
                include_retired=include_retired, native=native,
            )
        if native:
            evidence_lookup = self._finalize_native_episode_lookup(
                where=where, evidence_lookup=evidence_lookup,
                include_retired=include_retired, require_resolved=needs_resolved,
            )
        elif needs_resolved:
            carry = ", _rt_retired" if include_retired else ""
            evidence_lookup += f" WITH n{carry}, _has_resolved WHERE _has_resolved"
        return evidence_lookup, retired_label

    def _search_episode_embeddings_impl(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Sequence[str] | None = None,
        include_retired: bool = False,
        native: bool = False,
    ) -> list[dict[str, object]]:
        safe_limit = max(1, min(limit, 50))
        where = [
            "n.content_embedding IS NOT NULL",
            # Episodic.content_embedding is stored as a plain List on both Neo4j and FalkorDBLite,
            # so size() works natively and prefilters mismatched dimensions before cosine scoring.
            "size(n.content_embedding) = size($query_vector)",
            menhir_queue_episode_cypher("n"),
            "n.processing_state IS NOT NULL",
            # A FAILED enrichment keeps its text recallable here (#662); an erase tombstone
            # (also FAILED, substage deleted_by_user) is not, nor is an episode whose erase is
            # sealed but not yet applied.
            EPISODE_NOT_ERASED,
            non_structural_memory_cypher("n"),
            default_recall_visibility_cypher(
                "n",
                include_retired=include_retired,
                incoming_evidence="view_evidence" if native else None,
                native=native,
            ),
        ]
        params: dict[str, Any] = {
            "query_vector": query_vector,
            "limit": safe_limit,
            **tenant_scope_params(namespace),
        }
        if model is not None:
            where.append(
                "(coalesce(n.content_embedding_model, '') = $embedding_model"
                " OR coalesce(n.content_embedding_model, '') IN $legacy_embedding_models)"
            )
            params["embedding_model"] = model
            params["legacy_embedding_models"] = list(LEGACY_EMBEDDING_MODELS)
        if sources is not None:
            where.append("n.source IN $sources")
            params["sources"] = list(sources)
        # menhir #171: when scoped, lead with the index-friendly prefilter so the planner can
        # seek the :Episodic(namespace)/:Episodic(group_id) RANGE indexes. It is a superset;
        # tenant_scope_cypher below still decides membership. Unscoped (None) is unchanged.
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(verified_memory_scope_cypher("n"))
        dialect = FALKOR if native else NEO4J
        cosine = dialect.cosine_similarity(
            dialect.vector("n.content_embedding"), "$query_vector"
        )
        evidence_lookup, retired_label = self._episode_embedding_join_filters(
            where=where, params=params, namespace=namespace, subject_uuid=subject_uuid,
            resolved_only=resolved_only, include_retired=include_retired,
            dialect=FALKOR if native else NEO4J,
        )
        tail = f"""
            {evidence_lookup}
            WITH n{', _rt_retired' if include_retired else ''}, {cosine} AS cosine
            WHERE cosine IS NOT NULL
            RETURN n.uuid AS uuid, n.content AS content, n.source AS source,
                   n.session_id AS session_id,
                   toString(coalesce(n.reference_time, n.created_at)) AS reference_time,
                   {retired_label} AS memory_retired,
                   cosine
            ORDER BY cosine DESC, coalesce(n.reference_time, n.created_at) DESC, n.content,
                     n.session_id, n.source, n.uuid
            LIMIT $limit
            """
        # #574: a subject constraint pins a few receipts; the scan is exact and cheap there.
        if subject_uuid is None:
            rows = self._index_backed(
                EPISODIC_CONTENT_EMBEDDING, "n", where, tail, params, query_vector, safe_limit
            )
            if rows is not None:
                return rows
        try:
            return self.neo4j.execute(
                f"""
                MATCH (n:Episodic)
                WHERE {" AND ".join(where)}
                """ + tail,
                params=params,
            )
        except Exception as exc:
            if not (native and "Vector dimension mismatch" in str(exc)):
                raise
            return self._search_episode_embeddings_mixed_dim_native(
                where=where,
                evidence_lookup=evidence_lookup,
                retired_label=retired_label,
                include_retired=include_retired,
                params=params,
                query_vector=query_vector,
                limit=safe_limit,
            )

    @staticmethod
    def _cosine_similarity_py(
        candidate: object, query_vector: Sequence[float]
    ) -> float | None:
        """Cosine similarity on Neo4j's ``(1 + cos) / 2`` scale."""
        if not isinstance(candidate, (list, tuple)) or len(candidate) != len(query_vector):
            return None
        dot = 0.0
        norm_a = 0.0
        norm_b = 0.0
        for a, b in zip(candidate, query_vector, strict=True):
            fa = float(a)
            fb = float(b)
            dot += fa * fb
            norm_a += fa * fa
            norm_b += fb * fb
        if norm_a <= 0.0 or norm_b <= 0.0:
            return None
        return (1.0 + dot / ((norm_a ** 0.5) * (norm_b ** 0.5))) / 2.0

    def _search_episode_embeddings_mixed_dim_native(
        self,
        *,
        where: list[str],
        evidence_lookup: str,
        retired_label: str,
        include_retired: bool,
        params: dict[str, Any],
        query_vector: Sequence[float],
        limit: int,
    ) -> list[dict[str, object]]:
        """Score native episode embeddings in bounded pages when mixed-dimension vectors exist."""
        _ = include_retired
        page_size = 256
        after_id = -1
        top: list[dict[str, object]] = []

        def _sort_top(items: list[dict[str, object]]) -> list[dict[str, object]]:
            # Mirrors the Cypher ORDER BY (cosine DESC, reference_time DESC, content ASC,
            # session_id ASC, source ASC, uuid ASC). Parse the returned timestamp instead
            # of sorting its text. Float64 cosine scores may differ slightly from the engine.
            items.sort(
                key=lambda r: (
                    "" if r.get("content") is None else str(r["content"]),
                    "" if r.get("session_id") is None else str(r["session_id"]),
                    "" if r.get("source") is None else str(r["source"]),
                    "" if r.get("uuid") is None else str(r["uuid"]),
                )
            )
            items.sort(
                key=lambda r: (
                    float(r.get("cosine") or 0.0),
                    iso8601_sort_key(r.get("reference_time")),
                ),
                reverse=True,
            )
            return items[:limit]

        while True:
            page_params = {**params, "_after_id": after_id, "_page_size": page_size}
            rows = self.neo4j.execute(
                f"""
                MATCH (n:Episodic)
                WHERE id(n) > $_after_id AND {" AND ".join(where)}
                {evidence_lookup}
                RETURN id(n) AS _row_id, n.uuid AS uuid, n.content AS content, n.source AS source,
                       n.session_id AS session_id,
                       toString(coalesce(n.reference_time, n.created_at)) AS reference_time,
                       {retired_label} AS memory_retired,
                       n.content_embedding AS _embedding
                ORDER BY _row_id ASC
                LIMIT $_page_size
                """,
                params=page_params,
            )
            if not rows:
                break
            after_id = int(rows[-1]["_row_id"])
            for row in rows:
                row.pop("_row_id", None)
                sim = self._cosine_similarity_py(row.pop("_embedding", None), query_vector)
                if sim is None:
                    continue
                row["cosine"] = sim
                top.append(row)
            if len(top) > limit:
                top = _sort_top(top)
            if len(rows) < page_size:
                break
        return _sort_top(top)

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[dict[str, object]]:
        """Fetch up to ``+-window`` adjacent queue :Episodic turns in ``session_id`` (#1057)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).get_session_episode_neighbors(
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
        )

    def _get_session_episode_neighbors_neo4j(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[dict[str, object]]:
        """Fetch up to ``+-window`` adjacent queue :Episodic turns in ``session_id`` (#1057).

        Cypher-bounded via ``LIMIT $window`` on both sides of the anchor so long coding-agent
        sessions (hundreds of turns) never transfer the entire session over Bolt. Applies the
        same structural, visibility, and tenancy predicates as ``search_episode_embeddings``.
        """
        safe_window = max(0, min(int(window), 5))
        if not session_id or not anchor_uuid or safe_window <= 0:
            return []

        where = [
            "n.session_id = $session_id",
            menhir_queue_episode_cypher("n"),
            "n.processing_state IS NOT NULL",
            "n.processing_state <> 'FAILED'",
            # Same erase fences as search_episode_embeddings: a neighbor must not leak erased or
            # marker-sealed episode text (S3.1.4/F02).
            EPISODE_NOT_ERASED,
            non_structural_memory_cypher("n"),
            default_recall_visibility_cypher("n", native=False),
        ]
        params: dict[str, Any] = {
            "session_id": session_id,
            "anchor_uuid": anchor_uuid,
            "window": safe_window,
            **tenant_scope_params(namespace),
        }
        if sources is not None:
            where.append("n.source IN $sources")
            params["sources"] = list(sources)
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(verified_memory_scope_cypher("n"))
        base_where = " AND ".join(where)

        anchor_where = [
            "anchor.uuid = $anchor_uuid",
            "anchor.session_id = $session_id",
            verified_memory_scope_cypher("anchor"),
            entity_not_tombstoned_cypher("anchor"),
        ]
        if namespace_spellings(namespace) is not None:
            anchor_where.insert(0, tenant_scope_prefilter_cypher("anchor"))

        query = f"""
        MATCH (anchor:Episodic)
        WHERE {" AND ".join(anchor_where)}
        {episode_erasure_filter_cypher("anchor")}
        WITH anchor, coalesce(anchor.created_at, anchor.reference_time) AS anchor_ts
        CALL (anchor, anchor_ts) {{
            MATCH (n:Episodic)
            WHERE {base_where}
              AND (
                  coalesce(n.created_at, n.reference_time) < anchor_ts
                  OR (coalesce(n.created_at, n.reference_time) = anchor_ts AND n.uuid < anchor.uuid)
              )
            {episode_erasure_filter_cypher("n")}
            WITH n
            ORDER BY coalesce(n.created_at, n.reference_time) DESC, n.uuid DESC
            LIMIT $window
            RETURN collect(n) AS before_nodes
        }}
        CALL (anchor, anchor_ts) {{
            MATCH (n:Episodic)
            WHERE {base_where}
              AND (
                  coalesce(n.created_at, n.reference_time) > anchor_ts
                  OR (coalesce(n.created_at, n.reference_time) = anchor_ts AND n.uuid > anchor.uuid)
              )
            {episode_erasure_filter_cypher("n")}
            WITH n
            ORDER BY coalesce(n.created_at, n.reference_time) ASC, n.uuid ASC
            LIMIT $window
            RETURN collect(n) AS after_nodes
        }}
        WITH before_nodes + after_nodes AS neighbors
        UNWIND neighbors AS n
        RETURN n.uuid AS uuid, n.content AS content, n.source AS source,
               n.session_id AS session_id,
               toString(coalesce(n.reference_time, n.created_at)) AS reference_time,
               0.0 AS cosine
        ORDER BY coalesce(n.created_at, n.reference_time) ASC, n.uuid ASC
        """
        return self.neo4j.execute(query, params=params)
