"""Self-contained FalkorDBLite explorer queries (zero Neo4j driver/Cypher imports).

FalkorDB 4.22.1 shape of the explorer helpers in ``menhir.explorer.app``: the verbatim-skip
projection lookup is a plain ``OPTIONAL MATCH`` + ``head(collect(...))`` instead of a ``CALL (e)
{ ... }`` subquery, the entity connection count is an ``OPTIONAL MATCH`` + ``count(r)`` instead of
``COUNT { ... }``, and every projection map is an explicit ``{field: p.field, ...}`` literal
instead of Neo4j map-projection syntax ``p {.field, ...}``.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.verbatim_skip_status import (
    SKIP_PROJECTION_FIELDS,
    effective_processing_row,
    effective_state_cypher,
    projected_field_cypher,
)


def _skip_projection_lookup_cypher(
    node: str, projection: str, *, carry: str = ""
) -> str:
    """FalkorDB clause binding ``projection`` to the evidence projection of ``node``, else null.

    Replaces the Neo4j ``CALL (node) { ... UNION ... }`` subquery used by
    ``skip_projection_lookup_cypher``: FalkorDBLite has no correlated subqueries, so the lookup is
    a plain ``OPTIONAL MATCH`` filtered on ``extraction_skipped_for`` and ``head(collect(...))``
    keeps one row per ``node`` even when the uuid is held twice.
    """
    return (
        f"OPTIONAL MATCH ({projection}:Episodic) "
        f"WHERE {node}.extraction_skipped_for IS NOT NULL "
        f"AND {projection}.uuid = {node}.extraction_skipped_for "
        f"WITH {node}{carry}, head(collect({projection})) AS {projection}"
    )


def _skip_projection_map_cypher(projection: str) -> str:
    """FalkorDB expression for the ``skip_projection`` column ``effective_processing_row`` reads.

    Replaces the Neo4j map projection ``p {.field, ...}`` with an explicit
    ``{field: p.field, ...}`` literal over every field in ``SKIP_PROJECTION_FIELDS``.
    """
    fields = ", ".join(f"{field}: {projection}.{field}" for field in SKIP_PROJECTION_FIELDS)
    return f"CASE WHEN {projection} IS NULL THEN null ELSE {{{fields}}} END"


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


_SKIP_HELPER_KEYS = (
    "processing_substage", "extraction_skipped_for", "skip_projection",
    "extraction_projection_uuid",
)


def _project_status_rows(
    rows: list[dict[str, Any]], *, completed_key: str | None = None
) -> list[dict[str, Any]]:
    """Run each listed row through ``effective_processing_row`` and coerce what it copied.

    A row that is not a verbatim skip is unchanged apart from the helper columns being dropped.
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        effective = effective_processing_row(row)
        is_skip = effective is not None and effective is not row
        projected = dict(effective if is_skip else row)
        if is_skip:
            projected["processing_progress"] = float(projected.get("processing_progress") or 0.0)
            for key in (
                "processing_steps_total", "processing_steps_completed",
                "processing_llm_tasks_attempt", "processing_llm_tasks_total",
            ):
                projected[key] = int(projected.get(key) or 0)
            for key in ("processing_llm_last_task_at", "processing_heartbeat_at"):
                if projected.get(key) is not None:
                    projected[key] = str(projected[key])
            if projected.get("processing_started_at") is not None and "queued_at" in projected:
                projected["queued_at"] = str(projected["processing_started_at"])
            if completed_key and projected.get("processing_completed_at") is not None:
                projected[completed_key] = str(projected["processing_completed_at"])
        for key in (*_SKIP_HELPER_KEYS, "processing_started_at", "processing_completed_at"):
            projected.pop(key, None)
        out.append(projected)
    return out


# The raw columns ``effective_processing_row`` needs, returned with every projected list.
_SKIP_COLUMNS_CYPHER = (
    "e.processing_state AS processing_state,\n"
    "            e.processing_substage AS processing_substage,\n"
    "            e.extraction_skipped_for AS extraction_skipped_for,\n"
    "            " + _skip_projection_map_cypher("p") + " AS skip_projection,\n"
)

# Clause binding ``p`` to a skipped episode's evidence projection, then the effective state.
_EFFECTIVE_STATE_CYPHER = (
    "\n        " + _skip_projection_lookup_cypher("e", "p")
    + "\n        WITH e, p, " + effective_state_cypher("e", "p") + " AS effective_state\n"
)


@graph_operations("explorer")
class FalkorExplorerRepository:
    """Self-contained FalkorDBLite read queries backing the explorer UI."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def recent_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (e:Episodic)
            WITH e ORDER BY e.created_at DESC LIMIT $limit
            """
            + _skip_projection_lookup_cypher("e", "p") + """
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                toString(e.created_at) AS created_at,
                left(coalesce(e.content, ''), 140) AS preview,
                coalesce("""
            + projected_field_cypher("enriched_nodes_touched", "e", "p") + """, 0) AS nodes_touched,
                coalesce("""
            + projected_field_cypher("enriched_edges_touched", "e", "p") + """, 0) AS edges_touched
            ORDER BY e.created_at DESC
            """,
            params={"limit": limit},
        )

    def queued_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state IN ['PENDING', 'ENRICHING']
               OR (e.processing_state = 'READY' AND e.processing_substage = 'verbatim_skipped')
            """
            + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state IN ['PENDING', 'ENRICHING']
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """
            + _SKIP_COLUMNS_CYPHER + """
                e.processing_stage AS processing_stage,
                coalesce(toFloat(e.processing_progress), 0.0) AS processing_progress,
                coalesce(toInteger(e.processing_steps_total), 0) AS processing_steps_total,
                coalesce(toInteger(e.processing_steps_completed), 0) AS processing_steps_completed,
                coalesce(toInteger(e.processing_llm_tasks_attempt), 0)
                    AS processing_llm_tasks_attempt,
                coalesce(toInteger(e.processing_llm_tasks_total), 0)
                    AS processing_llm_tasks_total,
                toString(e.processing_llm_last_task_at) AS processing_llm_last_task_at,
                coalesce(toInteger(e.processing_attempts), 0) AS processing_attempts,
                toString(coalesce(e.processing_started_at, e.queued_at, e.created_at))
                    AS queued_at,
                toString(e.processing_heartbeat_at) AS processing_heartbeat_at,
                e.processing_error AS processing_error,
                left(coalesce(e.content, ''), 140) AS preview
            ORDER BY coalesce(e.processing_started_at, e.queued_at, e.created_at) ASC
            LIMIT $limit
            """,
            params={"limit": limit},
        )
        return _project_status_rows(rows)

    def failed_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state = 'FAILED'
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                e.processing_state AS processing_state,
                coalesce(toInteger(e.processing_attempts), 0) AS processing_attempts,
                toString(coalesce(e.processing_completed_at, e.processing_started_at,
                                  e.queued_at, e.created_at)) AS failed_at,
                e.processing_error AS processing_error,
                left(coalesce(e.content, ''), 140) AS preview
            ORDER BY coalesce(e.processing_completed_at, e.processing_started_at,
                              e.queued_at, e.created_at) DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )

    def recovered_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state = 'READY' AND toInteger(e.processing_attempts) > 1
            """
            + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state = 'READY'
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """
            + _SKIP_COLUMNS_CYPHER + """
                e.processing_stage AS processing_stage,
                coalesce(toFloat(e.processing_progress), 0.0) AS processing_progress,
                coalesce(toInteger(e.processing_attempts), 0) AS processing_attempts,
                toString(coalesce(e.processing_completed_at, e.created_at)) AS recovered_at,
                left(coalesce(e.content, ''), 140) AS preview
            ORDER BY coalesce(e.processing_completed_at, e.created_at) DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )
        return _project_status_rows(rows, completed_key="recovered_at")

    def successful_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state = 'READY'
              AND coalesce(toInteger(e.processing_attempts), 0) <= 1
            """
            + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state = 'READY'
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """
            + _SKIP_COLUMNS_CYPHER + """
                e.processing_stage AS processing_stage,
                coalesce(toFloat(e.processing_progress), 0.0) AS processing_progress,
                coalesce(toInteger(e.processing_attempts), 0) AS processing_attempts,
                toString(coalesce(e.processing_completed_at, e.created_at)) AS completed_at,
                left(coalesce(e.content, ''), 140) AS preview
            ORDER BY coalesce(e.processing_completed_at, e.created_at) DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )
        return _project_status_rows(rows, completed_key="completed_at")

    def recent_sessions(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (n)
            WHERE n.session_id IS NOT NULL
            RETURN
                n.session_id AS session_id,
                count(DISTINCT n) AS node_count,
                sum(CASE WHEN n:Episodic THEN 1 ELSE 0 END) AS episode_count,
                max(toString(n.created_at)) AS last_seen
            ORDER BY last_seen DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )

    def flagged_nodes(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (n)
            WHERE coalesce(n.user_flagged, false) = true
            RETURN
                n.uuid AS uuid,
                coalesce(n.name, n.uuid) AS name,
                labels(n) AS labels,
                n.scope AS scope,
                n.session_id AS session_id
            ORDER BY n.created_at DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )

    def candidates(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (n:Entity)
            WHERE n.scope = 'CANDIDATE'
              AND coalesce(n.approval_state, '') <> 'done'
            RETURN n.uuid AS uuid, n.name AS name, n.content AS content, n.source AS source,
                   n.candidate_cluster_id AS cluster_id, n.candidate_kind AS kind,
                   n.candidate_type AS type, n.candidate_label AS label,
                   n.candidate_evidence_strength AS evidence_strength,
                   n.candidate_distinct_sessions AS distinct_sessions,
                   n.candidate_first_seen AS first_seen, n.candidate_last_seen AS last_seen,
                   n.candidate_notes AS notes, n.created_at AS created_at
            ORDER BY coalesce(n.candidate_last_seen, n.created_at) DESC
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )

    def search_entities(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (n:Entity)
            WHERE $search_term = ''
               OR toLower(coalesce(n.name, '')) CONTAINS toLower($search_term)
               OR toLower(coalesce(n.summary, '')) CONTAINS toLower($search_term)
            OPTIONAL MATCH (n)-[r]-()
            WITH n, count(r) AS connection_count
            RETURN
                n.uuid AS uuid,
                coalesce(n.name, n.uuid) AS name,
                n.scope AS scope,
                n.session_id AS session_id,
                n.source AS source,
                coalesce(n.user_flagged, false) AS user_flagged,
                toString(n.last_accessed) AS last_accessed,
                connection_count,
                left(coalesce(n.summary, ''), 80) AS summary_preview
            ORDER BY connection_count DESC, coalesce(n.user_flagged, false) DESC, n.name ASC
            LIMIT $limit
            """,
            params={"search_term": query.strip(), "limit": limit},
        )

    def node_detail(self, uuid: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (n {uuid: $uuid})
            OPTIONAL MATCH (n)-[r]-(neighbor)
            WITH n, collect(DISTINCT {
                uuid: neighbor.uuid,
                name: coalesce(neighbor.name, neighbor.uuid),
                labels: labels(neighbor),
                scope: neighbor.scope,
                rel_type: type(r)
            })[0..12] AS neighbors
            OPTIONAL MATCH (e:Episodic)-[:MENTIONS]-(n)
            WITH n, neighbors, collect(DISTINCT {
                uuid: e.uuid,
                name: coalesce(e.name, e.uuid),
                created_at: toString(e.created_at),
                session_id: e.session_id
            })[0..10] AS episodes
            """
            + _skip_projection_lookup_cypher("n", "p", carry=", neighbors, episodes") + """
            RETURN {
                uuid: n.uuid,
                name: coalesce(n.name, n.uuid),
                labels: labels(n),
                scope: n.scope,
                session_id: n.session_id,
                user_id: n.user_id,
                source: n.source,
                user_flagged: coalesce(n.user_flagged, false),
                freshness: n.freshness,
                sharpness: n.sharpness,
                emotions: n.emotions,
                nodes_touched: """
            + projected_field_cypher("enriched_nodes_touched", "n", "p") + """,
                edges_touched: """
            + projected_field_cypher("enriched_edges_touched", "n", "p") + """,
                created_at: toString(n.created_at),
                last_accessed: toString(n.last_accessed),
                content: n.content,
                summary: n.summary,
                neighbors: [entry IN neighbors WHERE entry.uuid IS NOT NULL],
                episodes: [entry IN episodes WHERE entry.uuid IS NOT NULL]
            } AS detail
            """,
            params={"uuid": uuid},
        )
        if not rows:
            return None
        return rows[0]["detail"]

    def session_detail(self, session_id: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (n)
            WHERE n.session_id = $session_id
            RETURN
                $session_id AS session_id,
                count(DISTINCT n) AS node_count,
                sum(CASE WHEN n:Episodic THEN 1 ELSE 0 END) AS episode_count,
                collect(DISTINCT {
                    uuid: n.uuid,
                    name: coalesce(n.name, n.uuid),
                    labels: labels(n),
                    scope: n.scope,
                    source: n.source
                })[0..30] AS nodes
            """,
            params={"session_id": session_id},
        )
        if not rows or rows[0]["node_count"] == 0:
            return None
        return rows[0]

    def graph_elements(self, uuid: str, depth: int) -> dict[str, list[dict[str, Any]]]:
        clamped_depth = max(1, min(depth, 2))
        node_rows = self._repo.execute(
            f"""
            MATCH (seed {{uuid: $uuid}})
            OPTIONAL MATCH p=(seed)-[*1..{clamped_depth}]-(neighbor)
            WITH seed, collect(DISTINCT p) AS paths
            UNWIND CASE WHEN size(paths) = 0 THEN [null] ELSE paths END AS path
            UNWIND CASE WHEN path IS NULL THEN [seed] ELSE nodes(path) END AS node
            RETURN DISTINCT
                node.uuid AS uuid,
                coalesce(node.name, node.uuid) AS label,
                labels(node) AS labels,
                node.scope AS scope
            """,
            params={"uuid": uuid},
        )
        edge_rows = self._repo.execute(
            f"""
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
            """,
            params={"uuid": uuid},
        )
        return self._elements(node_rows, edge_rows)

    def session_graph_elements(self, session_id: str) -> dict[str, list[dict[str, Any]]]:
        node_rows = self._repo.execute(
            """
            MATCH (n)
            WHERE n.session_id = $session_id
            RETURN DISTINCT
                n.uuid AS uuid,
                coalesce(n.name, n.uuid) AS label,
                labels(n) AS labels,
                n.scope AS scope
            ORDER BY label ASC
            """,
            params={"session_id": session_id},
        )
        edge_rows = self._repo.execute(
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
        return self._elements(node_rows, edge_rows)

    @staticmethod
    def _elements(
        node_rows: list[dict[str, Any]], edge_rows: list[dict[str, Any]]
    ) -> dict[str, list[dict[str, Any]]]:
        """Shape raw node/edge rows into the cytoscape elements payload the explorer renders."""
        return {
            "nodes": [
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
            ],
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
                if row.get("source") and row.get("target")
            ],
        }
