"""Part of MemoryQueryRepository: Temporal facts, provenance, receipts, and adjacency reads for recall candidates.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

import json
from typing import Any

from menhir.domain.namespace import (
    normalize_namespace,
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
    row_erasure_gate_cypher,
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


def _parse_surface_keys(surface: str) -> dict[str, Any]:
    """The ``s`` name, ``b`` band and ``c`` reasons of one encoded MENTIONS surface.

    Bad JSON, non-dict JSON and wrong types each fall back to ``None`` for that key, so a
    malformed surface drops only itself.
    """
    try:
        data = json.loads(surface)
    except (TypeError, ValueError):
        return {"s": None, "b": None, "c": None}
    if not isinstance(data, dict):
        return {"s": None, "b": None, "c": None}
    name = data.get("s")
    band = data.get("b")
    reasons = data.get("c")
    return {
        "s": name if isinstance(name, str) else None,
        "b": band if isinstance(band, str) and band else None,
        "c": reasons if isinstance(reasons, list) else None,
    }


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

    def _visible_entity_match(self, predicate: str) -> str:
        """MATCH ``(n:Entity)`` rows a live lookup may serve; ends with only ``n`` bound.

        One definition for every entity lookup here: an ordinary, unretired memory of the caller's
        silo that is not withheld, not marked erased, and not in a silo an erase is running on.
        """
        base = (
            f"MATCH (n:Entity)\nWHERE {predicate} AND {non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
            f"AND {entity_not_withheld_cypher('n')} AND "
        )
        if self._dialect.native:
            # FalkorDB cannot use the retired check (a pattern comprehension) inside WHERE.
            visible = (
                "coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'\n"
                f"WITH n, NOT {memory_retired_cypher('n', native=True)} AS _n_active\n"
                "WHERE _n_active"
            )
        else:
            visible = default_recall_visibility_cypher("n", include_retired=False, native=False)
        return f"{base}{visible}\n{row_erasure_gate_cypher('n', 'n')}"

    def _live_mentions_match(self, predicate: str) -> str:
        """MATCH the MENTIONS edges whose episode a live lookup may serve; keeps ``e, m, n``."""
        retired_e = memory_retired_cypher(
            "e", protection_checked_by_caller=True, native=self._dialect.native,
            mentioning_episodes="[]",
        )
        return (
            "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
            f"WHERE {predicate} AND NOT {retired_e} AND {tenant_scope_cypher('e')} "
            f"AND {entity_not_withheld_cypher('e')}\n"
            f"{row_erasure_gate_cypher('e', 'e, m, n')}"
        )

    def _newest_mention_edges(
        self, predicate: str, *, params: dict[str, Any], limit: int,
    ) -> list[tuple[str, list[str]]]:
        """``(episode uuid, surfaces)`` of the newest ``limit`` live MENTIONS edges, one per edge."""
        rows = self.neo4j.execute(
            f"{self._live_mentions_match(predicate)}"
            "RETURN e.uuid AS episode_uuid, m['surfaces'] AS surfaces\n"
            "ORDER BY e.valid_at IS NULL, e.valid_at DESC, e.uuid\n"
            "LIMIT $edge_limit",
            params={**params, "edge_limit": limit},
        )
        return [
            (
                str(row.get("episode_uuid") or ""),
                [str(surface) for surface in row.get("surfaces") or [] if surface is not None],
            )
            for row in rows or []
        ]

    def _fetch_profile_entity_impl(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        query = (
            f"{self._visible_entity_match('n.uuid = $uuid')}"
            "RETURN n.uuid AS uuid, n.name AS name, n.entity_kind AS entity_kind, "
            "coalesce(n.is_self, false) AS is_self, n.entity_role AS entity_role, "
            "n.self_tier AS self_tier, coalesce(n.merged_from, []) AS merged_from"
        )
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
        # One batched read, capped at 200 distinct uuids so a caller can never widen the parameter
        # list. Entities with no stored kind are omitted.
        uuids = list(dict.fromkeys(uuids))[:200]
        if not uuids:
            return {}
        query = (
            f"{self._visible_entity_match('n.uuid IN $uuids')}"
            "RETURN n.uuid AS uuid, n.entity_kind AS entity_kind"
        )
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
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
            f"AND {entity_not_withheld_cypher('n')}"
        )
        # A native caller provides the mentioning-episode collections so the retired helper never
        # emits a pattern comprehension that shadows the query's own `e` bound in MATCH (Neo4j and
        # FalkorDB both reject that shadowing). An Episodic has no mentioning episodes, so `[]`.
        retired_e = memory_retired_cypher(
            'e', native=native, mentioning_episodes="[]"
        )
        episode_predicate = (
            f"n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> '' "
            f"AND {tenant_scope_cypher('e')} AND {entity_not_withheld_cypher('e')}"
        )
        surface_predicate = "any(s IN coalesce(m.surfaces, []) WHERE s CONTAINS $needle)"
        if native:
            retired_n = memory_retired_cypher(
                'n', native=True, mentioning_episodes="[(re:Episodic)-[:MENTIONS]->(n) | re]"
            )
            # FalkorDB cannot use either retired check (pattern comprehensions) inside WHERE:
            # project both first, then filter.
            visible = (
                "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
                f"WHERE {entity_predicate} "
                "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE' "
                f"AND {episode_predicate} AND {surface_predicate}\n"
                f"WITH e, n, NOT {retired_e} AS _e_active, NOT {retired_n} AS _n_active\n"
                "WHERE _e_active AND _n_active"
            )
        else:
            visible = (
                "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
                f"WHERE {entity_predicate} "
                f"AND {default_recall_visibility_cypher('n', include_retired=False, native=False)} "
                f"AND {episode_predicate} AND NOT {retired_e} AND {surface_predicate}"
            )
        query = (
            f"{visible}\n"
            f"{row_erasure_gate_cypher('e', 'e, n')}{row_erasure_gate_cypher('n', 'n')}"
            "RETURN DISTINCT n.uuid AS uuid, n.name AS name\n"
            "ORDER BY uuid\n"
            "LIMIT $limit"
        )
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
        params: dict[str, Any] = {"limit": max(1, int(limit)), **tenant_scope_params(namespace)}
        predicates = ["n.uuid IS NOT NULL"]
        if kind is not None:
            predicates.append("n.entity_kind = $entity_kind")
            params["entity_kind"] = kind
        # The cursor carries only the previous page's last uuid; the anchor row is resolved to its
        # own sort key in a separate query, so the cursor never has to carry the name (names are
        # scrubbed text). An anchor that vanished or may no longer be served matches no row, which
        # raises ``ListCursorExpired``.
        if after is not None:
            params["after_uuid"] = after
            anchor_rows = self.neo4j.execute(
                f"{self._visible_entity_match('n.uuid = $after_uuid')}"
                "RETURN toLower(coalesce(n.name, '')) AS sort_name",
                params=params,
            )
            if not anchor_rows:
                raise ListCursorExpired()
            params["anchor_sort"] = anchor_rows[0].get("sort_name") or ""
            predicates.append(
                "(toLower(coalesce(n.name, '')) > $anchor_sort "
                "OR (toLower(coalesce(n.name, '')) = $anchor_sort AND n.uuid > $after_uuid))"
            )
        page_query = (
            f"{self._visible_entity_match(' AND '.join(predicates))}"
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
        # The same episode filter as fetch_profile_mentions, so an entity's count and last_seen only
        # reflect episodes it is currently visible in.
        counts_query = (
            f"{self._live_mentions_match('n.uuid IN $uuids')}"
            "RETURN n.uuid AS uuid, count(DISTINCT e) AS mention_count, "
            "toString(max(e.valid_at)) AS last_seen"
        )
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
            f"AND {FACT_NOT_REDERIVE_PENDING} AND {tenant_scope_cypher('r')} "
            f"AND {entity_not_withheld_cypher('r')} AND NOT {stored_memory_retired_cypher('r')}"
        )

        def endpoint_where(variable: str) -> str:
            return (
                f"{tenant_scope_cypher(variable)} AND {entity_not_withheld_cypher(variable)} "
                f"AND coalesce({variable}.scope, 'PERSISTENT') <> 'CANDIDATE' "
                f"AND coalesce({variable}.freshness, 'ACTIVE') <> 'GONE'"
            )

        # Endpoint checks run once per distinct endpoint: evaluating retirement per input row
        # materialized every mentioning episode per fact (O(rows x mentions)). Collect the distinct
        # endpoints, keep the servable ones, then re-match the facts whose both endpoints survived.
        # Zero live endpoints -> `IN live` is false, so zero matching rows still return zero rows.
        # FalkorDB cannot evaluate the retired check's pattern comprehensions in a WHERE here, so it
        # is projected in a WITH and filtered on the alias (which Neo4j accepts too).
        query = (
            "MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)\n"
            f"WHERE {edge_where}\n"
            "WITH collect(DISTINCT a) + collect(DISTINCT b) AS ends\n"
            "UNWIND ends AS n\n"
            "WITH DISTINCT n\n"
            f"WHERE {endpoint_where('n')}\n"
            f"WITH n, NOT {memory_retired_cypher('n', native=native)} AS _n_live\n"
            "WHERE _n_live\n"
            f"{row_erasure_gate_cypher('n', 'n')}"
            "WITH collect(n.uuid) AS live\n"
            "MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)\n"
            f"WHERE {edge_where} AND a.uuid IN live AND b.uuid IN live\n"
            f"{row_erasure_gate_cypher('r', 'a, b, r')}"
            f"RETURN {',\n       '.join(_PROFILE_FACT_FIELDS)}\n"
            f"ORDER BY {order_by}"
        )
        return query if limit_param is None else f"{query}\nLIMIT {limit_param}"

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
        query = (
            "MATCH (c:EdgeInvalidationConflict)\n"
            "WHERE c.status = 'unresolved' AND "
            "(c.kept_edge_uuid IN $edge_uuids OR c.cause_edge_uuid IN $edge_uuids) "
            f"AND {tenant_scope_cypher('c')} AND {entity_not_withheld_cypher('c')}\n"
            f"{row_erasure_gate_cypher('c', 'c')}"
            "RETURN c.kept_edge_uuid AS kept_edge_uuid, c.cause_edge_uuid AS cause_edge_uuid, "
            "coalesce(c.kept_by, 'authority') AS kept_by, toString(c.created_at) AS created_at\n"
            "ORDER BY c.created_at, c.kept_edge_uuid, c.cause_edge_uuid"
        )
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
        if not node_uuids:
            return {
                "mention_count": 0, "first_seen": None, "last_seen": None,
                "surfaces": [], "sampled": False,
            }
        params: dict[str, Any] = {"uuids": list(node_uuids), **tenant_scope_params(namespace)}
        totals_rows = self.neo4j.execute(
            f"{self._live_mentions_match('n.uuid IN $uuids')}"
            "RETURN count(DISTINCT e) AS mention_count, "
            "toString(min(e.valid_at)) AS first_seen, toString(max(e.valid_at)) AS last_seen",
            params=params,
        )
        totals = dict(totals_rows[0]) if totals_rows else {}
        # Per-(episode, surface) rows, newest episodes first, so the caller can group by the
        # parsed name in Python: one name whose surfaces differ per episode (band/reasons/
        # proposal) is one name, not one row per episode. ``surface_limit`` caps MENTIONS edges;
        # one extra edge is read to detect that the cap was hit.
        cap = max(1, int(surface_limit))
        edges = self._newest_mention_edges("n.uuid IN $uuids", params=params, limit=cap + 1)
        surfaces = [
            {"surface": surface, "episode_uuid": episode}
            for episode, edge_surfaces in edges[:cap] for surface in edge_surfaces
        ]
        sampled = len(edges) > cap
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

        A bounded candidate-evidence read: the LIMIT counts edges, not surfaces. Edges are filtered
        the same way as ``fetch_profile_mentions``. Names and roles are parsed from the JSON in
        Python.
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
        edges = self._newest_mention_edges(
            "n.uuid = $node_uuid",
            params={"node_uuid": str(node_uuid), **tenant_scope_params(namespace)},
            limit=max(1, int(edge_limit)),
        )
        return [surface for _episode, surfaces in edges for surface in surfaces]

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

        The LIMIT counts edges, not surfaces; ``sampled`` marks a read that hit it.
        ``existing_uuids`` is one bounded existence read over the ``p`` uuids found on those
        surfaces, so no reader does one lookup per proposal.
        """
        if not node_uuid:
            return {"mentions": [], "existing_uuids": [], "sampled": False}
        cap = max(1, int(edge_limit))
        edges = self._newest_mention_edges(
            "n.uuid = $node_uuid",
            params={"node_uuid": str(node_uuid), **tenant_scope_params(namespace)},
            limit=cap + 1,  # one edge over the cap detects a sampled read
        )
        sampled = len(edges) > cap
        by_episode: dict[str, list[str]] = {}
        for episode, surfaces in edges[:cap]:
            if episode and surfaces:
                by_episode.setdefault(episode, []).extend(surfaces)
        mentions = [
            {"episode_uuid": episode, "surfaces": surfaces}
            for episode, surfaces in by_episode.items()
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

    def fetch_identity_proposals(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Identity proposals recorded on the MENTIONS ``p`` keys of visible ``person`` entities.

        Bounded read: the newest ``limit`` live MENTIONS edges whose surfaces carry a ``p`` key,
        filtered so BOTH the mentioning episode and the mentioned entity are served (I5/I7). Each
        proposal becomes a row ``{entity_uuid, proposed_uuid, namespace, episode_uuid, name, b, c}``
        parsed in Python; a self-pair, or a proposed entity that is not a visible ``person`` in the
        caller's silo, is dropped. With ``namespace=None`` the two nodes' normalised namespaces are
        compared explicitly so no cross-namespace pair is ever returned (I5).

        ``entity_uuids`` (optional) restricts the read to the mentioning entities named, so a caller
        asking about one exact pair finds its proposal even when the unbounded newest-edge window
        would push it past ``limit``.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_identity_proposals(
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def _mention_surface_query(
        self, *, entity_scope: str, return_clause: str, erasure_vars: str,
    ) -> str:
        """MATCH the newest live MENTIONS edges whose surfaces carry the ``$needle`` fragment.

        One definition for every surface-needle read: the entity side of
        ``_visible_entity_match`` (restricted to ``person`` entities) and the episode side of
        ``_live_mentions_match``, so an unserved entity or episode is filtered in the query
        rather than in Python. The needle is always a parameter (``$needle``), never inlined.
        ``entity_scope`` is appended to the entity predicate (empty, or an ``AND`` clause) and
        ``erasure_vars`` are the variables the row erasure gates bind.
        """
        native = self._dialect.native
        entity_predicate = (
            f"{non_derived_view_cypher('n')} "
            f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
            f"AND {entity_not_withheld_cypher('n')} AND n.entity_kind = $person_kind"
            f"{entity_scope}"
        )
        # An Episodic has no mentioning episodes, so the retired helper never emits a pattern
        # comprehension that would shadow this query's own ``e`` bound in MATCH (both engines
        # reject that shadowing); ``[]`` mirrors ``find_entities_by_relation_said``.
        retired_e = memory_retired_cypher('e', native=native, mentioning_episodes="[]")
        episode_predicate = f"{tenant_scope_cypher('e')} AND {entity_not_withheld_cypher('e')}"
        surface_predicate = "any(s IN coalesce(m.surfaces, []) WHERE s CONTAINS $needle)"
        if native:
            retired_n = memory_retired_cypher(
                'n', native=True, mentioning_episodes="[(re:Episodic)-[:MENTIONS]->(n) | re]"
            )
            # FalkorDB cannot use either retired check (pattern comprehensions) inside WHERE:
            # project both first, then filter.
            visible = (
                "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
                f"WHERE {entity_predicate} "
                "AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE' "
                "AND coalesce(n.freshness, 'ACTIVE') <> 'GONE' "
                f"AND {episode_predicate} AND {surface_predicate}\n"
                f"WITH e, n, m, NOT {retired_e} AS _e_active, NOT {retired_n} AS _n_active\n"
                "WHERE _e_active AND _n_active"
            )
        else:
            visible = (
                "MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)\n"
                f"WHERE {entity_predicate} "
                f"AND {default_recall_visibility_cypher('n', include_retired=False, native=False)} "
                f"AND {episode_predicate} AND NOT {retired_e} AND {surface_predicate}"
            )
        return (
            f"{visible}\n"
            f"{row_erasure_gate_cypher('e', erasure_vars)}"
            f"{row_erasure_gate_cypher('n', erasure_vars)}"
            f"{return_clause}"
        )

    def _fetch_identity_proposals_impl(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Newest ``limit`` proposal-bearing MENTIONS edges of visible ``person`` entities.

        Same eligibility predicate as ``fetch_mention_bands`` (reused helpers), plus the entity side
        of ``_visible_entity_match`` and the episode side of ``_live_mentions_match``, so an
        unserved entity or episode is filtered here rather than in Python. The surface predicate is
        the exact ``"p":`` key fragment the ingest writer serialises (``SurfaceRecorder`` writes
        canonical JSON with ``sort_keys=True``), built once in Python and passed as a parameter,
        matching ``find_entities_by_relation_said`` for ``r``. One extra edge is read to detect that
        the cap was hit.

        ``entity_uuids``, when given, adds ``n.uuid IN $entity_uuids`` (parameterised) so a caller
        resolving one exact pair is not bounded by the newest-edge window.
        """
        cap = max(1, int(limit))
        needle = '"p":'
        person_kind = "person"
        entity_scope = ""
        params: dict[str, Any] = {"needle": needle, "person_kind": person_kind}
        if entity_uuids is not None:
            uuid_list = list(entity_uuids)
            entity_scope = " AND n.uuid IN $entity_uuids"
            params["entity_uuids"] = uuid_list
            if not uuid_list:
                # No entity named -> no proposal can match; skip the read (still ``sampled`` False).
                return {"proposals": [], "sampled": False}
        query = self._mention_surface_query(
            entity_scope=entity_scope,
            return_clause=(
                "RETURN e.uuid AS episode_uuid, n.uuid AS entity_uuid, n.entity_kind AS entity_kind, "
                "coalesce(n.namespace, n.group_id, '') AS entity_namespace, m['surfaces'] AS surfaces\n"
                "ORDER BY e.valid_at IS NULL, e.valid_at DESC, e.uuid\n"
                "LIMIT $edge_limit"
            ),
            erasure_vars="e, n, m",
        )
        rows = self.neo4j.execute(
            query,
            params={
                **params,
                "edge_limit": cap + 1,  # one edge over the cap detects a sampled read
                **tenant_scope_params(namespace),
            },
        )
        sampled = len(rows) > cap
        candidates: list[tuple[str, str, str, str, str]] = []
        proposed_uuids: list[str] = []
        for row in rows[:cap]:
            episode_uuid = str(row.get("episode_uuid") or "")
            entity_uuid = str(row.get("entity_uuid") or "")
            if not episode_uuid or not entity_uuid:
                continue
            for surface in row.get("surfaces") or []:
                proposed = self._proposed_uuid(str(surface))
                if proposed is None or proposed == entity_uuid:
                    continue
                candidates.append(
                    (entity_uuid, proposed, str(row.get("entity_namespace") or ""),
                     episode_uuid, str(surface))
                )
                proposed_uuids.append(proposed)
        visible_proposed = self._visible_person_uuids(proposed_uuids, namespace=namespace)
        return {
            "proposals": self._parse_proposals(candidates, visible_proposed),
            "sampled": sampled,
        }

    def fetch_self_relation_evidence(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Self-relation evidence: ``r`` mentions of visible ``person`` entities plus profile facts.

        Bounded, read-only: the newest ``limit`` live MENTIONS edges whose surfaces carry an ``r``
        key, and the newest ``limit`` profile fact rows between a self entity and a non-self
        ``person`` in either direction. Each mention becomes a row
        ``{entity_uuid, namespace, episode_uuid, role}`` parsed in Python; a surface whose JSON is
        bad, is not an object, or whose ``r`` is not a non-empty string drops only itself. Rows are
        de-duplicated per (entity, episode, role). ``sampled`` is True when either read exceeded the
        cap.

        ``entity_uuids`` (optional) restricts both reads to the entities named; an empty list
        returns no rows without issuing a query.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_self_relation_evidence(
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def _fetch_self_relation_evidence_impl(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded, read-only self-relation evidence: ``r`` mentions and self/person profile facts.

        Two capped reads, each one row over the cap to detect a sampled read: the newest live
        MENTIONS edges of visible ``person`` entities whose surfaces carry the ``"r":`` fragment,
        and the newest profile fact rows between a self entity and a non-self ``person`` in either
        direction. Nothing is written and no read is unbounded.
        """
        cap = max(1, int(limit))
        if entity_uuids is not None and not entity_uuids:
            return {"mentions": [], "facts": [], "sampled": False}
        mentions, mentions_sampled = self._self_relation_mentions(
            namespace=namespace, cap=cap, entity_uuids=entity_uuids
        )
        facts, facts_sampled = self._self_relation_facts(
            namespace=namespace, cap=cap, entity_uuids=entity_uuids
        )
        return {
            "mentions": mentions,
            "facts": facts,
            "sampled": mentions_sampled or facts_sampled,
        }

    def _self_relation_mentions(
        self, *, namespace: str | None, cap: int, entity_uuids: list[str] | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Newest ``cap`` MENTIONS edges carrying an ``r`` role, de-duplicated per row key."""
        entity_scope = ""
        params: dict[str, Any] = {"needle": '"r":', "person_kind": "person"}
        if entity_uuids is not None:
            entity_scope = " AND n.uuid IN $entity_uuids"
            params["entity_uuids"] = list(entity_uuids)
        query = self._mention_surface_query(
            entity_scope=entity_scope,
            return_clause=(
                "RETURN e.uuid AS episode_uuid, n.uuid AS entity_uuid, "
                "coalesce(n.namespace, n.group_id, '') AS entity_namespace, "
                "m['surfaces'] AS surfaces\n"
                "ORDER BY e.valid_at IS NULL, e.valid_at DESC, e.uuid\n"
                "LIMIT $edge_limit"
            ),
            erasure_vars="e, n, m",
        )
        rows = self.neo4j.execute(
            query,
            params={
                **params,
                "edge_limit": cap + 1,
                **tenant_scope_params(namespace),
            },
        )
        sampled = len(rows) > cap
        mentions: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for row in rows[:cap]:
            episode_uuid = str(row.get("episode_uuid") or "")
            entity_uuid = str(row.get("entity_uuid") or "")
            if not episode_uuid or not entity_uuid:
                continue
            entity_namespace = normalize_namespace(str(row.get("entity_namespace") or ""))
            for surface in row.get("surfaces") or []:
                role = self._surface_role(str(surface))
                if role is None:
                    continue
                key = (entity_uuid, episode_uuid, role)
                if key in seen:
                    continue
                seen.add(key)
                mentions.append({
                    "entity_uuid": entity_uuid,
                    "namespace": entity_namespace,
                    "episode_uuid": episode_uuid,
                    "role": role,
                })
        return mentions, sampled

    def _self_relation_facts(
        self, *, namespace: str | None, cap: int, entity_uuids: list[str] | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Newest ``cap`` profile fact rows between a self entity and a non-self person."""
        predicate = (
            "((a.is_self = true AND b.entity_kind = $person_kind "
            "AND coalesce(b.is_self, false) = false) "
            "OR (b.is_self = true AND a.entity_kind = $person_kind "
            "AND coalesce(a.is_self, false) = false))"
        )
        params: dict[str, Any] = {"person_kind": "person", "fact_limit": cap + 1}
        if entity_uuids is not None:
            predicate = f"{predicate} AND (a.uuid IN $entity_uuids OR b.uuid IN $entity_uuids)"
            params["entity_uuids"] = list(entity_uuids)
        query = self._profile_fact_query(
            predicate, order_by=_PROFILE_FACT_ORDER, limit_param="$fact_limit"
        )
        rows = self.neo4j.execute(query, params={**params, **tenant_scope_params(namespace)})
        sampled = len(rows) > cap
        return [dict(row) for row in rows[:cap]], sampled

    @staticmethod
    def _surface_role(surface: str) -> str | None:
        """The ``r`` role of one encoded surface, or ``None`` (bad JSON/type/empty)."""
        try:
            data = json.loads(surface)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        role = data.get("r")
        return role if isinstance(role, str) and role else None

    def _visible_person_uuids(
        self, uuids: list[str], *, namespace: str | None
    ) -> dict[str, str]:
        """Which of ``uuids`` are visible ``person`` entities, keyed by uuid to normalised namespace.

        One bounded existence read (capped at 1000 distinct uuids). Non-``person`` and unserved
        rows are simply absent, so a proposed entity that is not a visible person is dropped by the
        caller.
        """
        wanted = list(dict.fromkeys(uuid for uuid in uuids if uuid))[:1000]
        if not wanted:
            return {}
        query = (
            f"{self._visible_entity_match('n.uuid IN $uuids AND n.entity_kind = $person_kind')}"
            "RETURN n.uuid AS uuid, coalesce(n.namespace, n.group_id, '') AS ns"
        )
        rows = self.neo4j.execute(
            query,
            params={
                "uuids": wanted,
                "person_kind": "person",
                **tenant_scope_params(namespace),
            },
        )
        result: dict[str, str] = {}
        for row in rows or []:
            uuid = row.get("uuid")
            if uuid:
                result[str(uuid)] = str(row.get("ns") or "")
        return result

    @staticmethod
    def _parse_proposals(
        candidates: list[tuple[str, str, str, str, str]],
        visible_proposed: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Turn ``(entity, proposed, entity_ns, episode, surface)`` tuples into proposal rows.

        A surface is dropped when its proposed entity is not a visible person, or when the two
        nodes' normalised namespaces differ (I5: no cross-namespace pair is ever listed). The
        surface JSON is parsed for ``s``/``b``/``c``; a bad surface drops only itself.
        """
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for entity_uuid, proposed_uuid, entity_ns, episode_uuid, surface in candidates:
            if proposed_uuid not in visible_proposed:
                continue
            if normalize_namespace(entity_ns) != normalize_namespace(
                visible_proposed[proposed_uuid]
            ):
                continue
            key = (entity_uuid, proposed_uuid, episode_uuid)
            if key in seen:
                continue
            parsed = _parse_surface_keys(surface)
            row: dict[str, Any] = {
                "entity_uuid": entity_uuid,
                "proposed_uuid": proposed_uuid,
                "namespace": normalize_namespace(entity_ns),
                "episode_uuid": episode_uuid,
                "name": parsed.get("s"),
                "b": parsed.get("b"),
                "c": parsed.get("c"),
            }
            seen.add(key)
            out.append(row)
        return out

    def _existing_entity_uuids(self, uuids: list[str], *, namespace: str) -> list[str]:
        """Which of ``uuids`` currently exist as visible entities (one bounded read)."""
        if not uuids:
            return []
        query = f"{self._visible_entity_match('n.uuid IN $uuids')}RETURN n.uuid AS uuid"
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
              WHERE {tenant_scope_cypher('epi')}
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH ()-[r:RELATES_TO {{uuid: id}}]->() WHERE {tenant_scope_cypher('r')}
              MATCH (epi:Episodic) WHERE epi.uuid IN r.episodes AND {tenant_scope_cypher('epi')}
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH (a:Episodic {{uuid: id}}) WHERE {tenant_scope_cypher('a')}
              RETURN null AS epi, a AS anchor
            }}
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
                AND {tenant_scope_cypher('receipt')}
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
                          acc + [ (r)-[:ADMITTED_ON]->(t:TurnEvidence) WHERE {tenant_scope_cypher('t')} | t.turn_id ])
                     AS all_turn_ids
        """
        if native:
            # Keep relationship joins inside each UNION branch: the native planner cannot
            # resolve node/property filters against aliases exported by a correlated UNION.
            episode_receipt = f"""
                OPTIONAL MATCH (receipt:Episodic {{resolved_episode_uuid: epi.uuid}})
                WHERE {tenant_scope_cypher('receipt')}
                OPTIONAL MATCH (receipt)-[:ADMITTED_ON]->(t:TurnEvidence)
                WHERE {tenant_scope_cypher('t')}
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
                    WHERE {tenant_scope_cypher('epi')}
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH ()-[r:RELATES_TO {{uuid:id}}]->() WHERE {tenant_scope_cypher('r')}
                    UNWIND coalesce(r.episodes, []) AS episode_id
                    WITH DISTINCT id, episode_id
                    MATCH (epi:Episodic {{uuid:episode_id}})
                    WHERE {tenant_scope_cypher('epi')}
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH (a:Episodic {{uuid:id}}) WHERE {tenant_scope_cypher('a')}
                    OPTIONAL MATCH (a)-[:ADMITTED_ON]->(t:TurnEvidence)
                    WHERE {tenant_scope_cypher('t')}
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
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Read each eligible physical edge once; no write/reinforcement policy here.

        Explicitly scoped reads require known membership for both endpoints and the
        relationship. A legacy relationship with no stamp of its own counts when both
        endpoints are in the same silo. An omitted scope keeps the established unscoped
        traversal.
        """
        unique_uuids = list(dict.fromkeys(candidate_uuids))
        if len(unique_uuids) < 2:
            return []
        # CF-247: retain the shared typed edge set used by the reinforcement writer.
        # Canonical orientation removes the reverse traversal without merging distinct
        # parallel relationships (DISTINCT retains the physical relationship variable).
        query = f"""
            MATCH (a)-[r:{adjacency_edge_pattern()}]-(b)
            WHERE a.uuid IN $candidate_uuids AND b.uuid IN $candidate_uuids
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
            "candidate_uuids": unique_uuids,
            **tenant_scope_params(namespace),
            **same_memory_scope_params(),
        }
        return self.neo4j.execute(query, params=params)
