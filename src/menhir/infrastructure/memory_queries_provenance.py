"""Part of MemoryQueryRepository: Temporal facts, provenance, receipts, and adjacency reads for recall candidates.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

import json
from typing import Any

from menhir.domain.namespace import (
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
)
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    marker_native_match_cypher,
)
from menhir.infrastructure.cypher import (
    Cypher,
    FACT_TEMPORAL_FIELDS,
    FACT_NOT_REDERIVE_PENDING,
    memory_timestamp_cypher,
    non_derived_view_cypher,
    SHADOW_CANDIDATE_FACT_EDGE_FIELDS,
)
from menhir.infrastructure.memory_queries_core import MemoryQueryBase

#: Profile fact reads: a fact is live when it is neither expired nor invalidated.
_PROFILE_FACT_LIVE_EXPR = (
    "CASE WHEN r.expired_at IS NULL AND r.invalid_at IS NULL THEN 0 ELSE 1 END"
)
_PROFILE_FACT_ORDER = (
    f"{_PROFILE_FACT_LIVE_EXPR}, r.created_at IS NULL, r.created_at DESC, r.uuid"
)
#: Raised when a listing cursor's anchor row no longer exists (erased between pages). A ``ValueError`` so routes and MCP tools already map it to a client error.
_LIST_CURSOR_EXPIRED_MESSAGE = "cursor expired; list again from the start"


class ListCursorExpired(ValueError):
    """The listing cursor's anchor entity is gone; the caller must list again from the start."""

    def __init__(self, message: str = _LIST_CURSOR_EXPIRED_MESSAGE) -> None:
        super().__init__(message)


_PROFILE_FACT_FIELDS = (
    "r.uuid AS uuid",
    "r.fact AS fact",
    "r.name AS name",
    "a.uuid AS source_uuid",
    "a.name AS source_name",
    "b.uuid AS target_uuid",
    "b.name AS target_name",
    "toString(r.valid_at) AS valid_at",
    "toString(r.invalid_at) AS invalid_at",
    "toString(r.created_at) AS created_at",
    "toString(r.expired_at) AS expired_at",
    "toString(r.reference_time) AS reference_time",
    "r['ended_by_reason'] AS ended_by_reason",
    "r['ended_by_episode'] AS ended_by_episode",
    "r['ended_by_edge'] AS ended_by_edge",
    "r.episodes AS episodes",
)


class MemoryProvenanceMixin(MemoryQueryBase):
    """Temporal facts, provenance, receipts, and adjacency reads for recall candidates."""

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Fetch bi-temporal fact-edge state for candidate entity nodes."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_temporal_facts(
            node_uuids, namespace=namespace
        )

    def _fetch_temporal_facts_impl(
        self, node_uuids: list[str], *, namespace: str | None = None, native: bool = False,
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        if native:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND {tenant_scope_cypher('r')}"
                )
                .with_clause(
                    f"n, r, m, "
                    f"NOT {memory_retired_cypher('n', native=True)} AS _n_active, "
                    f"NOT {memory_retired_cypher('m', native=True)} AS _m_active"
                )
                .where("_n_active AND _m_active")
                .return_fields(FACT_TEMPORAL_FIELDS)
                .order_by("n.uuid, r.created_at IS NULL, r.created_at DESC, r.fact, r.valid_at, r.invalid_at, r.uuid")
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND NOT {memory_retired_cypher('n', native=False)} "
                    f"AND NOT {memory_retired_cypher('m', native=False)} "
                    f"AND {tenant_scope_cypher('r')}"
                )
                .return_fields(FACT_TEMPORAL_FIELDS)
                .order_by("n.uuid, r.created_at IS NULL, r.created_at DESC, r.fact, r.valid_at, r.invalid_at, r.uuid")
                .build())
        return self.neo4j.execute(
            query, params={"uuids": node_uuids, **tenant_scope_params(namespace)},
        )

    def fetch_profile_entity(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        """Fetch one ordinary entity for a profile read, or None when it is not visible."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_profile_entity(
            node_uuid=node_uuid, namespace=namespace
        )

    def _fetch_profile_entity_impl(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        native = self._dialect.native
        fields = (
            "n.uuid AS uuid",
            "n.name AS name",
            "n.entity_kind AS entity_kind",
            "coalesce(n.is_self, false) AS is_self",
            "n.entity_role AS entity_role",
            "n.self_tier AS self_tier",
            "coalesce(n.merged_from, []) AS merged_from",
        )
        base_where = (
            f"n.uuid = $uuid AND {non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')}"
        )
        if native:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} "
                    "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                    "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'"
                )
                .with_clause(f"n, NOT {memory_retired_cypher('n', native=True)} AS _n_active")
                .where("_n_active")
                .return_fields(fields)
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} AND "
                    f"{default_recall_visibility_cypher('n', include_retired=False, native=False)}"
                )
                .return_fields(fields)
                .build())
        rows = self.neo4j.execute(
            query, params={"uuid": node_uuid, **tenant_scope_params(namespace)}
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["merged_from"] = [str(value) for value in row.get("merged_from") or []]
        return row

    def fetch_entity_kinds(
        self, uuids: list[str], namespace: str
    ) -> dict[str, str]:
        """Fetch the stored ``entity_kind`` of each visible entity, keyed by uuid."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_entity_kinds(
            uuids, namespace
        )

    def _fetch_entity_kinds_impl(
        self, uuids: list[str], namespace: str
    ) -> dict[str, str]:
        # Same eligibility predicate as ``fetch_profile_entity`` (reused helpers). One batched
        # read, capped at 200 distinct uuids so a caller can never widen the parameter list.
        # Entities with no stored kind are omitted, so the result maps only the visible
        # entities that carry one.
        uuids = list(dict.fromkeys(uuids))[:200]
        if not uuids:
            return {}
        native = self._dialect.native
        fields = ("n.uuid AS uuid", "n.entity_kind AS entity_kind")
        base_where = (
            f"n.uuid IN $uuids AND {non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')}"
        )
        if native:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} "
                    "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                    "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'"
                )
                .with_clause(f"n, NOT {memory_retired_cypher('n', native=True)} AS _n_active")
                .where("_n_active")
                .return_fields(fields)
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} AND "
                    f"{default_recall_visibility_cypher('n', include_retired=False, native=False)}"
                )
                .return_fields(fields)
                .build())
        rows = self.neo4j.execute(
            query, params={"uuids": uuids, **tenant_scope_params(namespace)}
        )
        return {
            str(row["uuid"]): str(row["entity_kind"])
            for row in rows
            if row.get("entity_kind") is not None
        }

    def find_entities_by_relation_said(
        self, *, namespace: str, role: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        """Entities an episode called by the relation ``role`` ("my brother") in ``namespace``.

        Same eligibility predicate as ``fetch_profile_entity`` (reused helpers), restricted to
        entities that have a ``MENTIONS`` edge from a visible, non-retired episode whose
        ``surfaces`` list contains a string containing the exact needle ``"r":"<role>"``. The
        needle is built once in Python and passed as a parameter. Distinct entities, ordered by
        uuid, ``LIMIT $limit``. Read-only; the same rows on both engines.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).find_entities_by_relation_said(
            namespace=namespace, role=role, limit=limit
        )

    def _find_entities_by_relation_said_impl(
        self, *, namespace: str, role: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        native = self._dialect.native
        # The surface string is the canonical JSON dict; the needle is the exact "r":"<role>" key
        # fragment, escaped by json.dumps so a role can never break out of the quoted value.
        needle = '"r":' + json.dumps(role)
        entity_predicate = (
            f"{non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')}"
        )
        # A native caller provides the mentioning-episode collections so the retired helper never
        # emits a pattern comprehension that shadows the query's own `e` bound in MATCH (Neo4j and
        # FalkorDB both reject that shadowing). An Episodic has no mentioning episodes, so `[]`.
        retired_e = memory_retired_cypher(
            'e', native=native, mentioning_episodes="[]"
        )
        episode_predicate = (
            f"n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> '' "
            f"AND {tenant_scope_cypher('e')}"
        )
        surface_predicate = "any(s IN coalesce(m.surfaces, []) WHERE s CONTAINS $needle)"
        if native:
            retired_n = memory_retired_cypher(
                'n', native=True, mentioning_episodes="[(re:Episodic)-[:MENTIONS]->(n) | re]"
            )
            query = (Cypher()
                .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
                .where(
                    f"{entity_predicate} "
                    "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                    "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE' "
                    f"AND {episode_predicate} "
                    f"AND {surface_predicate}"
                )
                # FalkorDB cannot use either retired check (pattern comprehensions) inside WHERE:
                # project both first, then filter.
                .with_clause(
                    f"n, NOT {retired_e} AS _e_active, NOT {retired_n} AS _n_active"
                )
                .where("_e_active AND _n_active")
                .return_fields(("DISTINCT n.uuid AS uuid", "n.name AS name"))
                .order_by("uuid")
                .limit("$limit")
                .build())
        else:
            query = (Cypher()
                .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
                .where(
                    f"{entity_predicate} "
                    f"AND {default_recall_visibility_cypher('n', include_retired=False, native=False)} "
                    f"AND {episode_predicate} AND NOT {retired_e} "
                    f"AND {surface_predicate}"
                )
                .return_fields(("DISTINCT n.uuid AS uuid", "n.name AS name"))
                .order_by("uuid")
                .limit("$limit")
                .build())
        rows = self.neo4j.execute(
            query,
            params={
                "needle": needle,
                "limit": max(1, int(limit)),
                **tenant_scope_params(namespace),
            },
        )
        return [
            {"uuid": str(row.get("uuid") or ""), "name": str(row.get("name") or "")}
            for row in rows
            if row.get("uuid")
        ]

    def list_profile_entities(
        self, *, namespace: str, kind: str | None = None, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        """List ordinary entities in ``namespace``, optionally of one ``kind``, in name order.

        ``after`` is the uuid of the last row of the previous page. When the anchor row no longer
        exists (erased between pages) this raises ``ListCursorExpired``.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).list_profile_entities(
            namespace=namespace, kind=kind, limit=limit, after=after
        )

    def _list_profile_entities_impl(
        self, *, namespace: str, kind: str | None = None, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        native = self._dialect.native
        base_where = (
            f"{non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')}"
        )
        params: dict[str, Any] = {"limit": max(1, int(limit)), **tenant_scope_params(namespace)}
        if kind is not None:
            base_where = f"{base_where} AND n.entity_kind = $entity_kind"
            params["entity_kind"] = kind
        if native:
            eligibility = (
                f"{base_where} "
                "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'"
            )
            # FalkorDB cannot use the retired check (a pattern comprehension) inside WHERE:
            # project it first, as _fetch_profile_entity_impl does.
            active_filter = (
                f"\nWITH n, NOT {memory_retired_cypher('n', native=True)} AS _n_active"
                "\nWHERE _n_active"
            )
        else:
            active_filter = ""
            eligibility = (
                f"{base_where} AND "
                f"{default_recall_visibility_cypher('n', include_retired=False, native=False)}"
            )
        # The cursor carries only the previous page's last uuid; the anchor row is resolved to its
        # own sort key in a separate query (the same expression applied to ``n``), so the cursor
        # never has to carry the name (names are scrubbed text). A vanished anchor makes the anchor
        # query match no row, which raises ``ListCursorExpired`` here.
        # Mention counts come from a separate query shaped like the totals query in
        # ``_fetch_profile_mentions_impl``.
        if after is not None:
            params["after_uuid"] = after
            anchor_query = (
                "MATCH (a:Entity {uuid: $after_uuid})\n"
                f"WHERE {tenant_scope_cypher('a')}\n"
                "RETURN toLower(coalesce(a.name, '')) AS sort_name"
            )
            anchor_rows = self.neo4j.execute(anchor_query, params=params)
            if not anchor_rows:
                raise ListCursorExpired()
            params["anchor_sort"] = anchor_rows[0].get("sort_name") or ""
        cursor_clause = ""
        if after is not None:
            cursor_clause = (
                "\n  AND (toLower(coalesce(n.name, '')) > $anchor_sort "
                "OR (toLower(coalesce(n.name, '')) = $anchor_sort AND n.uuid > $after_uuid))"
            )
        page_query = (
            "MATCH (n:Entity)\n"
            f"WHERE {eligibility}{cursor_clause}{active_filter}\n"
            "RETURN n.uuid AS uuid, n.name AS name, n.entity_kind AS entity_kind, "
            "coalesce(n.is_self, false) AS is_self, "
            "toLower(coalesce(n.name, '')) AS sort_name\n"
            "ORDER BY sort_name, uuid\n"
            "LIMIT $limit"
        )
        page_rows = self.neo4j.execute(page_query, params=params)
        rows = [
            {
                "uuid": str(row.get("uuid") or ""),
                "name": str(row.get("name") or ""),
                "entity_kind": row.get("entity_kind"),
                "is_self": bool(row.get("is_self")),
                "mention_count": 0,
                "last_seen": None,
            }
            for row in page_rows
        ]
        if not rows:
            return rows
        # Retired episodes are excluded with the shared helper, exactly as fetch_profile_mentions
        # does, so an entity's count and last_seen only reflect episodes it is currently visible in.
        retired_e = memory_retired_cypher(
            'e', protection_checked_by_caller=True, native=native, mentioning_episodes="[]"
        )
        counts_query = (Cypher()
            .match("(e:Episodic)-[:MENTIONS]->(n:Entity)")
            .where(
                f"n.uuid IN $uuids AND NOT {retired_e} AND {tenant_scope_cypher('e')}"
            )
            .return_fields((
                "n.uuid AS uuid",
                "count(DISTINCT e) AS mention_count",
                "toString(max(e.valid_at)) AS last_seen",
            ))
            .build())
        counts_rows = self.neo4j.execute(
            counts_query, params={**params, "uuids": [row["uuid"] for row in rows]}
        )
        counts_by_uuid = {str(count.get("uuid")): count for count in counts_rows}
        for row in rows:
            count = counts_by_uuid.get(row["uuid"])
            if count is not None:
                row["mention_count"] = int(count.get("mention_count") or 0)
                row["last_seen"] = count.get("last_seen")
        return rows

    def fetch_profile_facts(
        self, *, node_uuids: list[str], namespace: str, limit: int
    ) -> list[dict[str, object]]:
        """Fetch profile facts touching the given nodes, in stored direction."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_profile_facts(
            node_uuids=node_uuids, namespace=namespace, limit=limit
        )

    def _profile_fact_query(
        self, match_predicate: str, *, order_by: str, limit_param: str | None
    ) -> str:
        native = self._dialect.native
        edge_where = (
            f"{match_predicate} AND {self._fact_text_present} "
            f"AND {FACT_NOT_REDERIVE_PENDING} AND {tenant_scope_cypher('r')}"
        )
        if native:
            # Retirement once per distinct endpoint: evaluating it per input row materialized every
            # mentioning episode per fact (O(rows x mentions)), because DISTINCT dedupes results only
            # after the expression has run for each row. So collect the distinct endpoints first,
            # unwind them, and retire-filter the deduplicated nodes, then re-match the facts keeping
            # only edges whose both endpoints survived. Zero live endpoints -> `IN live` is false, so
            # zero matching rows still return zero rows. (The builder cannot chain a second MATCH after
            # the WITH chain, so this branch is assembled by hand.)
            live_predicate = f"NOT {memory_retired_cypher('n', native=True)}"
            query = (
                "MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)\n"
                f"WHERE {edge_where}\n"
                "WITH collect(DISTINCT a) + collect(DISTINCT b) AS ends\n"
                "UNWIND ends AS n\n"
                "WITH DISTINCT n\n"
                # FalkorDB cannot evaluate the predicate's pattern comprehensions in a WHERE here;
                # project it in a WITH and filter on the alias (as the old per-row query did).
                f"WITH n, {live_predicate} AS _n_live\n"
                "WHERE _n_live\n"
                "WITH collect(n.uuid) AS live\n"
                "MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)\n"
                f"WHERE {edge_where} AND a.uuid IN live AND b.uuid IN live\n"
                f"RETURN {',\n       '.join(_PROFILE_FACT_FIELDS)}\n"
                f"ORDER BY {order_by}"
            )
            if limit_param is not None:
                query = f"{query}\nLIMIT {limit_param}"
            return query
        builder = (Cypher()
            .match("(a:Entity)-[r:RELATES_TO]->(b:Entity)")
            .where(
                f"{edge_where} "
                f"AND NOT {memory_retired_cypher('a', native=False)} "
                f"AND NOT {memory_retired_cypher('b', native=False)}"
            ))
        builder = builder.return_fields(_PROFILE_FACT_FIELDS).order_by(order_by)
        if limit_param is not None:
            builder = builder.limit(limit_param)
        return builder.build()

    def _fetch_profile_facts_impl(
        self, *, node_uuids: list[str], namespace: str, limit: int
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        query = self._profile_fact_query(
            "(a.uuid IN $uuids OR b.uuid IN $uuids)",
            order_by=_PROFILE_FACT_ORDER, limit_param="$limit",
        )
        return self.neo4j.execute(
            query,
            params={
                "uuids": list(node_uuids),
                "limit": max(1, int(limit)),
                **tenant_scope_params(namespace),
            },
        )

    def fetch_profile_facts_by_uuid(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        """Fetch profile facts by edge uuid, with the same columns and filters."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_profile_facts_by_uuid(
            edge_uuids=edge_uuids, namespace=namespace
        )

    def _fetch_profile_facts_by_uuid_impl(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        if not edge_uuids:
            return []
        query = self._profile_fact_query(
            "r.uuid IN $edge_uuids", order_by="r.uuid", limit_param=None
        )
        return self.neo4j.execute(
            query,
            params={"edge_uuids": list(edge_uuids), **tenant_scope_params(namespace)},
        )

    def fetch_fact_conflicts(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        """Fetch unresolved edge-invalidation conflicts touching the given edges."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_fact_conflicts(
            edge_uuids=edge_uuids, namespace=namespace
        )

    def _fetch_fact_conflicts_impl(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        if not edge_uuids:
            return []
        query = (Cypher()
            .match("(c:EdgeInvalidationConflict)")
            .where(
                "c.status = 'unresolved' AND "
                "(c.kept_edge_uuid IN $edge_uuids OR c.cause_edge_uuid IN $edge_uuids) "
                f"AND {tenant_scope_cypher('c')}"
            )
            .return_fields((
                "c.kept_edge_uuid AS kept_edge_uuid",
                "c.cause_edge_uuid AS cause_edge_uuid",
                "coalesce(c.kept_by, 'authority') AS kept_by",
                "toString(c.created_at) AS created_at",
            ))
            .order_by("c.created_at, c.kept_edge_uuid, c.cause_edge_uuid")
            .build())
        return self.neo4j.execute(
            query,
            params={"edge_uuids": list(edge_uuids), **tenant_scope_params(namespace)},
        )

    def fetch_profile_mentions(
        self, *, node_uuids: list[str], namespace: str, surface_limit: int
    ) -> dict[str, Any]:
        """Fetch mention totals and surface forms for the given nodes."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_profile_mentions(
            node_uuids=node_uuids, namespace=namespace, surface_limit=surface_limit
        )

    def _fetch_profile_mentions_impl(
        self, *, node_uuids: list[str], namespace: str, surface_limit: int
    ) -> dict[str, Any]:
        native = self._dialect.native
        if not node_uuids:
            return {
                "mention_count": 0, "first_seen": None, "last_seen": None,
                "surfaces": [], "sampled": False,
            }
        retired_e = memory_retired_cypher(
            'e', protection_checked_by_caller=True, native=native, mentioning_episodes="[]"
        )
        base_where = (
            f"n.uuid IN $uuids AND NOT {retired_e} AND {tenant_scope_cypher('e')}"
        )
        params: dict[str, Any] = {"uuids": list(node_uuids), **tenant_scope_params(namespace)}
        totals_query = (Cypher()
            .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
            .where(base_where)
            .return_fields((
                "count(DISTINCT e) AS mention_count",
                "toString(min(e.valid_at)) AS first_seen",
                "toString(max(e.valid_at)) AS last_seen",
            ))
            .build())
        totals_rows = self.neo4j.execute(totals_query, params=params)
        totals = dict(totals_rows[0]) if totals_rows else {}
        # Per-(episode, surface) rows, newest episodes first, so the caller can group by the
        # parsed name in Python: one name whose surfaces differ per episode (band/reasons/
        # proposal) is one name, not one row per episode. The cap bounds the (episode, surface)
        # expansion, not distinct names (which were previously collapsed away by the raw-surface
        # GROUP BY and pushed out by the LIMIT).
        # ``surface_limit`` is the EDGE cap: the newest ``surface_limit`` MENTIONS edges are
        # expanded (LIMIT before UNWIND, so cost is O(cap), not O(mentions)); one extra edge
        # is read to detect that the cap was hit.
        cap = max(1, int(surface_limit))
        surfaces_query = (Cypher()
            .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
            .where(base_where)
            .with_clause("e, m")
            .order_by("e.valid_at DESC")
            .limit("$edge_limit")
            .unwind("m['surfaces'] AS s")
            .return_fields(("e.uuid AS episode_uuid", "s AS surface"))
            .build())
        surface_rows = self.neo4j.execute(
            surfaces_query, params={**params, "edge_limit": cap + 1},
        )
        surfaces: list[dict[str, Any]] = []
        episodes_seen: list[str] = []
        for surface_row in surface_rows or []:
            row = dict(surface_row)
            episode = str(row.get("episode_uuid") or "")
            if episode not in episodes_seen:
                episodes_seen.append(episode)
            if len(episodes_seen) > cap:
                break
            surfaces.append({"surface": str(row.get("surface") or ""), "episode_uuid": episode})
        sampled = len(episodes_seen) > cap
        first_seen_total = totals.get("first_seen")
        last_seen_total = totals.get("last_seen")
        return {
            "mention_count": int(totals.get("mention_count") or 0),
            "first_seen": str(first_seen_total) if first_seen_total is not None else None,
            "last_seen": str(last_seen_total) if last_seen_total is not None else None,
            "surfaces": surfaces,
            "sampled": sampled,
        }

    def fetch_identity_evidence(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        """Raw surface strings of the node's newest ``edge_limit`` MENTIONS edges, for identity match.

        A bounded candidate-evidence read: the LIMIT applies to the (newest-first) edges before the
        ``UNWIND`` of ``m.surfaces``, so a node with many mentions never expands more than
        ``edge_limit`` edges' worth of surfaces. Retired and out-of-tenant edges are filtered the
        same way as ``fetch_profile_mentions``. Names and roles are parsed from the JSON in Python.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_identity_evidence(
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def _fetch_identity_evidence_impl(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        if not node_uuid:
            return []
        native = self._dialect.native
        retired_e = memory_retired_cypher(
            'e', protection_checked_by_caller=True, native=native, mentioning_episodes="[]"
        )
        query = (Cypher()
            .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
            .where(
                f"n.uuid = $node_uuid AND NOT {retired_e} AND {tenant_scope_cypher('e')}"
            )
            .with_clause("e, m")
            .order_by("e.valid_at DESC")
            .limit("$edge_limit")
            .unwind("m['surfaces'] AS s")
            .return_fields(("s AS surface",))
            .build())
        rows = self.neo4j.execute(
            query,
            params={
                "node_uuid": str(node_uuid),
                "edge_limit": max(1, int(edge_limit)),
                **tenant_scope_params(namespace),
            },
        )
        return [str(row.get("surface")) for row in rows or [] if row.get("surface") is not None]

    def fetch_mention_bands(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 500
    ) -> dict[str, Any]:
        """Bounded per-(episode, surface) MENTIONS rows plus the existence of proposed uuids."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_mention_bands(
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def _fetch_mention_bands_impl(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 500
    ) -> dict[str, Any]:
        """Newest ``edge_limit`` MENTIONS edges' surfaces per episode, plus proposal existence.

        The LIMIT applies to the (newest-first) edges before the ``UNWIND`` of ``m.surfaces``,
        so a node with many mentions never expands more than ``edge_limit`` edges' worth of
        surfaces; ``sampled`` marks a full read. ``existing_uuids`` is one bounded existence
        read over the ``p`` uuids found on those surfaces, so no reader does one lookup per
        proposal.
        """
        if not node_uuid:
            return {"mentions": [], "existing_uuids": [], "sampled": False}
        native = self._dialect.native
        cap = max(1, int(edge_limit))
        retired_e = memory_retired_cypher(
            'e', protection_checked_by_caller=True, native=native, mentioning_episodes="[]"
        )
        query = (Cypher()
            .match("(e:Episodic)-[m:MENTIONS]->(n:Entity)")
            .where(
                f"n.uuid = $node_uuid AND NOT {retired_e} AND {tenant_scope_cypher('e')}"
            )
            .with_clause("e, m")
            .order_by("e.valid_at DESC")
            .limit("$edge_limit")
            .unwind("m['surfaces'] AS s")
            .return_fields(("e.uuid AS episode_uuid", "s AS surface"))
            .build())
        rows = self.neo4j.execute(
            query,
            params={
                "node_uuid": str(node_uuid),
                "edge_limit": cap + 1,  # one edge over the cap detects a sampled read
                **tenant_scope_params(namespace),
            },
        )
        order: list[str] = []
        by_episode: dict[str, list[str]] = {}
        for row in rows or []:
            episode = row.get("episode_uuid")
            surface = row.get("surface")
            if episode is None or surface is None:
                continue
            episode = str(episode)
            if episode not in by_episode:
                by_episode[episode] = []
                order.append(episode)
            by_episode[episode].append(str(surface))
        sampled = len(order) > cap
        order = order[:cap]
        mentions = [
            {"episode_uuid": episode, "surfaces": by_episode[episode]} for episode in order
        ]
        proposals = sorted({
            proposed
            for row in mentions for surface in row["surfaces"]
            if (proposed := self._proposed_uuid(surface)) is not None
        })
        existing = self._existing_entity_uuids(proposals, namespace=namespace)
        return {"mentions": mentions, "existing_uuids": existing, "sampled": sampled}

    @staticmethod
    def _proposed_uuid(surface: str) -> str | None:
        """The ``p`` proposal uuid of one encoded surface, or ``None`` (bad JSON/type)."""
        try:
            data = json.loads(surface)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        proposed = data.get("p")
        return proposed if isinstance(proposed, str) and proposed else None

    def _existing_entity_uuids(self, uuids: list[str], *, namespace: str) -> list[str]:
        """Which of ``uuids`` currently exist as visible entities (one bounded read)."""
        if not uuids:
            return []
        native = self._dialect.native
        base_where = (
            f"n.uuid IN $uuids AND {non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')}"
        )
        if native:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} "
                    "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                    "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'"
                )
                .with_clause(f"n, NOT {memory_retired_cypher('n', native=True)} AS _n_active")
                .where("_n_active")
                .return_fields(("n.uuid AS uuid",))
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)")
                .where(
                    f"{base_where} AND "
                    f"{default_recall_visibility_cypher('n', include_retired=False, native=False)}"
                )
                .return_fields(("n.uuid AS uuid",))
                .build())
        rows = self.neo4j.execute(
            query, params={"uuids": list(uuids), **tenant_scope_params(namespace)}
        )
        return [str(row.get("uuid")) for row in rows or [] if row.get("uuid")]


    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Fetch fact-EDGE identity (not just node state) for candidate entity nodes.

        Stage 1 of shadow-mode context composition
        (.agent/archive/plans/menhir-context-composition-production-integration.md) selects at
        fact-edge granularity, not entity granularity -- one entity can carry many
        competing fact-edges (e.g. "Rachel moved to Chicago" / "Rachel moved to Austin" /
        "Rachel moved to the suburbs" are three distinct RELATES_TO edges on the same
        Rachel node). fetch_temporal_facts() above returns only node_uuid + fact text +
        timestamps, which collapses those three into indistinguishable rows under one
        node_uuid. This returns the edge's own uuid plus both endpoints' uuid/name so a
        caller can tell which specific claim was selected.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_candidate_fact_edges(node_uuids)

    def _fetch_candidate_fact_edges_impl(
        self, node_uuids: list[str], *, native: bool = False
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        if native:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING}"
                )
                .with_clause(
                    f"n, r, m, "
                    f"NOT {memory_retired_cypher('n', native=True)} AS _n_active, "
                    f"NOT {memory_retired_cypher('m', native=True)} AS _m_active"
                )
                .where("_n_active AND _m_active")
                .return_fields(SHADOW_CANDIDATE_FACT_EDGE_FIELDS)
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND NOT {memory_retired_cypher('n', native=False)} "
                    f"AND NOT {memory_retired_cypher('m', native=False)}"
                )
                .return_fields(SHADOW_CANDIDATE_FACT_EDGE_FIELDS)
                .build())
        return self.neo4j.execute(query, params={"uuids": node_uuids})

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope).

        Unions independent graph signals per node, each as a pattern comprehension so there is
        no cartesian blow-up across them:
          - first-class ``SUPPORTED_BY`` :Evidence kinds (the L4 provenance model),
          - the ``structure_project`` of every structural node the candidate is ``ANCHORED_TO``
            (drives both the ``file`` evidence anchor and the candidate's project scope),
          - the ``structure_path`` of every structural node the candidate is ``ANCHORED_TO``
            (provides the file path for each anchor),
          - the ``source`` of episodes that ``MENTIONS`` the node.
        Mapping source labels -> evidence kinds, the project pick, and the final union are
        applied in the service layer (domain policy), not here -- raw signals only."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_candidate_provenance(node_uuids, namespace=namespace)

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        """Raw "who said it" signals for recall result ids, in ONE batched query.

        Each id resolves as exactly one of: an Entity (contributing episodes are the
        ``MENTIONS`` episodes), a RELATES_TO fact edge (episodes whose uuid is in
        ``r.episodes``), or a pending anchor (the anchor is itself the episode). Entities and
        edges are tenant-scoped to ``namespace`` (no filter when None);
        anchors are scoped the same way.

        Per contributing Graphiti episode the query joins Menhir's receipt anchor
        (``receipt.resolved_episode_uuid = epi.uuid``, indexed; see ``fetch_node_receipts``):
        source is ``coalesce(receipt.source, epi.source)`` (Graphiti stamps a placeholder
        ``'message'`` on ``epi`` until Menhir overwrites it, so the receipt wins), first-seen is
        ``coalesce(receipt.reference_time, epi.valid_at, epi.created_at)`` and the turn ids come
        from the receipt's ``ADMITTED_ON`` edges. Returns one row per matched id with
        ``uuid``, ``sources`` (distinct, may include null), ``first_seen_at`` (min, string) and
        ``turn_evidence_ids`` (distinct, at most 5). Ids matching nothing, and entities or edges
        with no contributing episode (Views, projection- or scan-built nodes), return no row, so
        they carry no provenance and no label. Raw signals only -- classification is in the
        domain (``derive_recall_provenance``)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_result_provenance(uuids, namespace)

    def _fetch_result_provenance_impl(
        self, uuids: list[str], namespace: str | None, *, native: bool = False
    ) -> list[dict[str, object]]:
        if not uuids:
            return []
        query = f"""
            UNWIND $uuids AS id
            CALL {{
              WITH id
              MATCH (n:Entity {{uuid: id}}) WHERE {tenant_scope_cypher('n')}
              MATCH (epi:Episodic)-[:MENTIONS]->(n)
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH ()-[r:RELATES_TO {{uuid: id}}]->() WHERE {tenant_scope_cypher('r')}
              MATCH (epi:Episodic) WHERE epi.uuid IN r.episodes
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH (a:Episodic {{uuid: id}}) WHERE {tenant_scope_cypher('a')}
              RETURN null AS epi, a AS anchor
            }}
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
            WITH id, epi, coalesce(receipt, anchor) AS rec
            WITH id, rec,
                 coalesce(rec.source, epi.source) AS source,
                 coalesce({memory_timestamp_cypher('rec.reference_time')},
                          {memory_timestamp_cypher('epi.valid_at')},
                          {memory_timestamp_cypher('epi.created_at')}) AS first_seen
            WITH id,
                 collect(DISTINCT source) AS sources,
                 min(first_seen) AS first_seen_dt,
                 collect({{rec: rec, fs: first_seen}}) AS eps
            UNWIND eps AS e
            WITH id, sources, first_seen_dt, e ORDER BY e.fs
            WITH id, sources, first_seen_dt, collect(e.rec)[0..5] AS earliest
            RETURN id AS uuid, sources, toString(first_seen_dt) AS first_seen_at,
                   reduce(acc = [], r IN earliest |
                          acc + [ (r)-[:ADMITTED_ON]->(t:TurnEvidence) | t.turn_id ])
                     AS all_turn_ids
        """
        if native:
            # Keep relationship joins inside each UNION branch: the native planner cannot
            # resolve node/property filters against aliases exported by a correlated UNION.
            episode_receipt = """
                OPTIONAL MATCH (receipt:Episodic {resolved_episode_uuid: epi.uuid})
                OPTIONAL MATCH (receipt)-[:ADMITTED_ON]->(t:TurnEvidence)
                RETURN epi.uuid AS episode_uuid, receipt.uuid AS receipt_uuid,
                       coalesce(receipt.source, epi.source) AS source,
                       toString(coalesce(receipt.reference_time, epi.valid_at, epi.created_at)) AS first_seen,
                       collect(DISTINCT t.turn_id) AS turn_ids
            """
            query = f"""
                UNWIND $uuids AS id
                CALL {{
                    WITH id
                    MATCH (n:Entity {{uuid:id}}) WHERE {tenant_scope_cypher('n')}
                    MATCH (epi:Episodic)-[:MENTIONS]->(n)
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH ()-[r:RELATES_TO {{uuid:id}}]->() WHERE {tenant_scope_cypher('r')}
                    UNWIND coalesce(r.episodes, []) AS episode_id
                    WITH DISTINCT id, episode_id
                    MATCH (epi:Episodic {{uuid:episode_id}})
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH (a:Episodic {{uuid:id}}) WHERE {tenant_scope_cypher('a')}
                    OPTIONAL MATCH (a)-[:ADMITTED_ON]->(t:TurnEvidence)
                    RETURN null AS episode_uuid, a.uuid AS receipt_uuid, a.source AS source,
                           toString(a.reference_time) AS first_seen, collect(DISTINCT t.turn_id) AS turn_ids
                }}
                WITH id, collect(DISTINCT source) AS sources, min(first_seen) AS first_seen_at,
                     collect({{fs:first_seen, turns:turn_ids, receipt:receipt_uuid}}) AS eps
                UNWIND eps AS e
                WITH id, sources, first_seen_at, e ORDER BY e.fs
                WITH id, sources, first_seen_at, collect(CASE WHEN e.receipt IS NOT NULL THEN e.turns END)[0..5] AS earliest
                RETURN id AS uuid, sources, first_seen_at,
                       reduce(acc=[], turns IN earliest | acc + turns) AS all_turn_ids
            """
        rows = self.neo4j.execute(
            query,
            params={"uuids": uuids, **tenant_scope_params(namespace)},
            timeout_s=10.0,
        )
        for row in rows:
            seen: list[object] = []
            for t in row.pop("all_turn_ids", None) or []:
                if t is not None and t not in seen:
                    seen.append(t)
            row["turn_evidence_ids"] = seen[:5]
        return rows

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node (the "show me the sources" read): the source episodes that
        ``MENTIONS`` it, its first-class ``SUPPORTED_BY`` :Evidence, and its ``ANCHORED_TO``
        structural paths. Returns None when no node has that uuid (or, with ``namespace``, none
        in that namespace; mentioning episodes of another namespace are not returned).

        Each episode also carries ``episode_id``: the uuid of Menhir's receipt node for that
        write (#92). The node that MENTIONS an entity is the one Graphiti mints inside
        ``add_episode``; the ``episode_id`` a caller was handed names Menhir's own anchor, which
        records the Graphiti uuid as ``resolved_episode_uuid`` when enrichment completes. Without
        the reverse lookup here, provenance names a uuid the caller has never seen and cannot
        match to its receipt. ``episode_id`` is null for episodes enriched before the anchor
        recorded it, or by a path that does not.

        The receipt lookup runs once per mentioning episode and is re-aggregated before the
        evidence/anchor comprehensions, so the three signals stay independent (no cartesian
        blow-up). ``episodic_resolved_episode_uuid_idx`` backs the lookup; without it this is a
        label scan per episode."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_node_receipts(
            node_uuid, namespace=namespace
        )

    def fetch_adjacency_pairs(
        self,
        candidate_uuids: list[str],
        context_uuids: list[str] | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Read each eligible physical edge once; no write/reinforcement policy here.

        Explicitly scoped reads require known membership for both endpoints and the
        relationship. A legacy relationship with no stamp of its own counts when both
        endpoints are in the same silo. An omitted scope keeps the established unscoped
        traversal.
        """
        all_uuids = list(dict.fromkeys(candidate_uuids + (context_uuids or [])))
        if not candidate_uuids or len(all_uuids) < 2:
            return []
        # CF-247: retain the shared typed edge set used by the reinforcement writer.
        # Canonical orientation removes the reverse traversal without merging distinct
        # parallel relationships (DISTINCT retains the physical relationship variable).
        query = f"""
            MATCH (a)-[r:{adjacency_edge_pattern()}]-(b)
            WHERE a.uuid IN $all_uuids AND b.uuid IN $all_uuids
              AND (a.uuid IN $candidate_uuids OR b.uuid IN $candidate_uuids)
              AND a.uuid < b.uuid
              AND {verified_memory_scope_cypher("a")}
              AND {verified_memory_scope_cypher("b")}
              AND ({verified_memory_scope_cypher("r")}
                   OR (r.namespace IS NULL AND r.group_id IS NULL
                       AND {same_memory_scope_cypher("a", "b", dialect=self._dialect)}))
              AND {entity_not_withheld_cypher("a")}
              AND {entity_not_withheld_cypher("b")}
              AND {entity_not_withheld_cypher("r")}
            WITH a, b, r,
                 NOT {memory_retired_cypher("a", native=self._dialect.native)} AS a_active,
                 NOT {memory_retired_cypher("b", native=self._dialect.native)} AS b_active
            WHERE a_active AND b_active
              AND NOT {stored_memory_retired_cypher("r")}
              AND coalesce(a.scope, 'PERSISTENT') <> 'CANDIDATE'
              AND coalesce(b.scope, 'PERSISTENT') <> 'CANDIDATE'
              AND coalesce(a.freshness, 'ACTIVE') <> 'GONE'
              AND coalesce(b.freshness, 'ACTIVE') <> 'GONE'
            {marker_native_match_cypher("a", "_ema")}
            {marker_native_match_cypher("b", "_emb")}
            {marker_native_match_cypher("r", "_emr")}
            {fence_idle_match_cypher("a", fence_var="_efa")}
            {fence_idle_match_cypher("b", fence_var="_efb")}
            {fence_idle_match_cypher("r", fence_var="_efr")}
              AND (r.namespace IS NOT NULL OR r.group_id IS NOT NULL)
            WITH a, b, r, _ema, _emb, _emr, _efa, _efb, _efr
            WHERE _ema IS NULL AND _emb IS NULL AND _emr IS NULL
              AND {fence_idle_cypher("_efa")} AND {fence_idle_cypher("_efb")}
              AND {fence_idle_cypher("_efr")}
            WITH DISTINCT a, b, r
            RETURN a.uuid AS source, b.uuid AS target,
                   r.weight AS weight, r.uuid AS edge_uuid,
                   toString(r.valid_at) AS valid_at, toString(r.invalid_at) AS invalid_at,
                   toString(r.created_at) AS created_at, toString(r.expired_at) AS expired_at
            """
        params = {
            "all_uuids": all_uuids,
            "candidate_uuids": list(dict.fromkeys(candidate_uuids)),
            **tenant_scope_params(namespace),
            **same_memory_scope_params(),
        }
        return self.neo4j.execute(query, params=params)
