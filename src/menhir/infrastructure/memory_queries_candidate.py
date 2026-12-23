"""Part of MemoryQueryRepository: Assertion embedding search and candidate metadata hydration.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from datetime import (
    UTC,
    datetime,
)
from typing import Any

from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.temporal import search_valid_at_allows
from menhir.infrastructure.base.graph_reads import entity_not_tombstoned_cypher, entity_read_fence_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    FENCE_LABEL,
    fence_idle_cypher,
    fence_key_cypher,
    marker_native_match_cypher,
)
from menhir.infrastructure.scalar_read_guards import scalar_assertion_visible
from menhir.infrastructure.vector_indexes import TYPED_ASSERTION_NAME_EMBEDDING
from menhir.infrastructure.cypher import (
    Cypher,
    ENTITY_METADATA_FIELDS,
    view_provenance_live_field,
)
from menhir.infrastructure.verifier_repository import candidate_verifier_evidence_cypher
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


class CandidateHydrationMixin(MemoryQueryBase):
    """Assertion embedding search and candidate metadata hydration."""

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
    ) -> list[dict[str, object]]:
        """Cosine hits over `:TypedAssertion` observation embeddings (Phase 4a.2 observation lane).

        The recall pipeline is otherwise `:Entity`-only (`fetch_candidate_metadata` matches `(n:Entity)`),
        so a typed-scalar observation is never searched. This is the observation lane's candidate search,
        mirroring `search_episode_embeddings` but over the assertion log. Only MATERIALIZABLE observations
        are candidates -- current (`NOT superseded`) and bound (`NOT binding_pending`); a superseded or
        unbound row must never surface. Scoped by `namespace` (assertions carry `namespace`, not
        `group_id`). Returns the assertion id + `stated_span` (the recall surface / user's own words) +
        cosine + the slot/subject identity a downstream deterministic View-authority lookup needs."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).search_assertion_embeddings(
            query_vector,
            limit=limit,
            namespaces=namespaces,
            vector_catalog=self._vector_catalog,
        )

    def _search_assertion_embeddings_impl(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
        native: bool = False,
    ) -> list[dict[str, object]]:
        safe_limit = max(1, min(limit, 500))
        cosine = (
            "1 - vec.cosineDistance(a.name_embedding, vecf32($query_vector))"
            if native
            else "vector.similarity.cosine(a.name_embedding, $query_vector)"
        )
        # Never publish pending work. valid_at is not bounded here: a future-dated fact is kept
        # and labelled downstream; only an unparseable valid_at is dropped (Python post-filter).
        where = [
            "a.name_embedding IS NOT NULL",
            scalar_assertion_visible("a"),
            # A stale-dimension embedding is skipped, not raised on (mirrors search_episode_embeddings);
            # `where` feeds both the scan and the index-candidate post-filter.
            *([] if native else ["size(a.name_embedding) = size($query_vector)"]),
            "NOT coalesce(a.superseded, false)",
            "($namespaces IS NULL OR a.namespace IN $namespaces)",
        ]
        # Use the three identities in the assertion erasure inventory, for every path. The
        # namespace fence is NOT matched inline (its label scan breaks the index-only plan);
        # it is applied after the read by `_drop_erasing_namespace_rows`.
        read_fences = f"""
            {marker_native_match_cypher("a", "_assertion_marker", id_prop="assertion_id")}
            {marker_native_match_cypher("a", "_source_marker", id_prop="episode_uuid")}
            {marker_native_match_cypher("a", "_subject_marker", id_prop="subject_uuid")}
            WITH a, _assertion_marker, _source_marker, _subject_marker
            WHERE _assertion_marker IS NULL AND _source_marker IS NULL AND _subject_marker IS NULL
        """
        tail = f"""
            {read_fences}
            WITH a, {cosine} AS cosine
            WHERE cosine IS NOT NULL
            RETURN a.assertion_id AS assertion_id, a.stated_span AS stated_span, cosine,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier,
                   a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at,
                   coalesce(a.count_object, '') AS count_object,
                   coalesce(a.count_family, '') AS count_family,
                   {fence_key_cypher("a")} AS _fence_key
            ORDER BY cosine DESC, a.assertion_id
            LIMIT $limit
            """
        params = {"query_vector": query_vector, "namespaces": namespaces, "limit": safe_limit}
        rows = self._index_backed(
            TYPED_ASSERTION_NAME_EMBEDDING, "a", where, tail, params, query_vector, safe_limit
        )
        if rows is not None:
            return self._drop_erasing_namespace_rows(
                [row for row in rows if search_valid_at_allows(row.get("valid_at"))]
            )
        try:
            rows = self.neo4j.execute(
                f"MATCH (a:TypedAssertion) WHERE {' AND '.join(where)}" + tail, params=params
            )
            return self._drop_erasing_namespace_rows(
                [row for row in rows if search_valid_at_allows(row.get("valid_at"))]
            )
        except Exception as exc:
            if not (native and "Vector dimension mismatch" in str(exc)):
                raise
            return self._search_assertion_embeddings_mixed_dim_native(
                where=where, read_fences=read_fences, params=params, query_vector=query_vector,
                safe_limit=safe_limit,
            )

    def _drop_erasing_namespace_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop rows whose namespace fence has an erase in flight; strip the ``_fence_key`` column.

        One bounded read over the distinct keys of ``rows`` (portable plain MATCH). A failing read
        propagates: unfiltered rows are never returned.
        """
        if not rows:
            return rows
        keys = sorted({str(row.get("_fence_key") or "default") for row in rows})
        erasing = {
            str(fence.get("namespace_key"))
            for fence in self.neo4j.execute(
                f"MATCH (f:{FENCE_LABEL}) WHERE f.namespace_key IN $keys "
                f"AND NOT ({fence_idle_cypher('f')}) RETURN f.namespace_key AS namespace_key",
                params={"keys": keys},
            )
        }
        kept: list[dict[str, Any]] = []
        for row in rows:
            key = str(row.pop("_fence_key", None) or "default")
            if key not in erasing:
                kept.append(row)
        return kept

    def _search_assertion_embeddings_mixed_dim_native(
        self, *, where: list[str], read_fences: str, params: dict[str, Any],
        query_vector: list[float], safe_limit: int,
    ) -> list[dict[str, object]]:
        """Page and score a variable-dimension Falkor cohort without weakening admission."""
        page_size = 256
        after_id = -1
        top: list[dict[str, object]] = []
        while True:
            page_params = {**params, "_after_id": after_id, "_page_size": page_size}
            rows = self.neo4j.execute(
                f"MATCH (a:TypedAssertion) WHERE id(a) > $_after_id AND {' AND '.join(where)} "
                + read_fences
                + "RETURN id(a) AS _row_id, a.assertion_id AS assertion_id, "
                "a.stated_span AS stated_span, a.name_embedding AS _embedding, "
                "a.subject_uuid AS subject_uuid, a.subject_display AS subject_display, "
                "a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind, "
                "a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier, "
                "a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at, "
                "coalesce(a.count_object, '') AS count_object, "
                "coalesce(a.count_family, '') AS count_family, "
                f"{fence_key_cypher('a')} AS _fence_key "
                "ORDER BY _row_id ASC LIMIT $_page_size",
                params=page_params,
            )
            if not rows:
                break
            after_id = int(rows[-1]["_row_id"])
            for row in rows:
                row.pop("_row_id", None)
            for row in self._drop_erasing_namespace_rows(rows):
                if not search_valid_at_allows(row.get("valid_at")):
                    continue
                sim = self._cosine_similarity_py(row.pop("_embedding", None), query_vector)
                if sim is None:
                    continue
                row["cosine"] = sim
                top.append(row)
            if len(top) > safe_limit:
                top.sort(
                    key=lambda r: (
                        -float(r.get("cosine") or 0.0),
                        str(r.get("assertion_id") or ""),
                    )
                )
                top = top[:safe_limit]
            if len(rows) < page_size:
                break
        top.sort(
            key=lambda r: (-float(r.get("cosine") or 0.0), str(r.get("assertion_id") or ""))
        )
        return top[:safe_limit]

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced `:TypedAssertion` observations by id (Phase 4a.2).

        The Entity hydration path (`fetch_candidate_metadata`) matches `(n:Entity)` only, so an
        observation candidate would be dropped as `meta is None`. This is the parallel non-Entity
        hydration keyed by `assertion_id`. Returns only MATERIALIZABLE rows (current + bound), so a row
        that was superseded between search and hydrate is dropped rather than surfaced stale."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_assertion_candidate_metadata(assertion_ids)

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Fetch scoring-relevant fields for candidate nodes."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_candidate_metadata(node_uuids)

    def _fetch_candidate_metadata_impl(
        self, node_uuids: list[str], *, native: bool = False
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        # belief_commit is an optional frontier-era property. Parameterized dynamic
        # access avoids a Neo4j "property key does not exist" warning on legacy graphs
        # where the token has never been created, while preserving a normal null value.
        metadata_fields = tuple(
            "n[$belief_commit_key] AS belief_commit"
            if field == "n.belief_commit AS belief_commit"
            else field
            for field in ENTITY_METADATA_FIELDS
        )
        params: dict[str, Any] = {"uuids": node_uuids, "belief_commit_key": "belief_commit"}
        if native:
            metadata_fields = tuple(
                view_provenance_live_field(incoming_evidence="view_evidence", native=True)
                if field.endswith(" AS view_provenance_live") else
                f"{memory_retired_cypher('n', native=True)} AS memory_retired"
                if field.endswith(" AS memory_retired") else
                "CASE WHEN n.target_date IS NOT NULL AND n.target_date < $today THEN true ELSE false END AS target_date_passed"
                if field.endswith(" AS target_date_passed") else field
                for field in metadata_fields
            )
            params["today"] = datetime.now(UTC).date().isoformat()
        # This hydrates all entity lanes, including file-linked candidates that do not
        # originate in Graphiti search. Keep redacted metadata available to diagnostic callers.
        builder = (
            Cypher().match("(n:Entity)")
            .where("n.uuid IN $uuids", entity_not_tombstoned_cypher("n"))
            .raw(entity_read_fence_cypher("n"))
        )
        if native:
            builder.raw("CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence }")
        query = builder.return_fields((
            *metadata_fields, "toString(n.valid_at) AS valid_at",
            "n.activation_pending AS activation_pending", candidate_verifier_evidence_cypher(),
            "n.entity_kind AS entity_kind",
        )).build()
        return self.neo4j.execute(
            query,
            params=params,
        )
