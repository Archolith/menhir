"""Self-contained Neo4j explorer read queries (zero FalkorDB imports or branches).

Extracted verbatim from ``menhir.explorer.app`` so the explorer's read surface can be
served by the Neo4j backend directly. Every Cypher string, the effective-state helpers and
``_project_status_rows`` are byte-for-byte the ones the explorer app used; only the
``repo`` argument became ``self._repo``.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.explorer_reads import (
    fetch_graph_elements,
    fetch_node_detail,
    fetch_session_graph_elements,
    fill_projection_errors,
)
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.verbatim_skip_status import (
    effective_processing_row,
    effective_state_cypher,
    projected_field_cypher,
    skip_projection_lookup_cypher,
    skip_projection_map_cypher,
)


_EFFECTIVE_STATE_CYPHER = (
    "\n        " + skip_projection_lookup_cypher("e", "p")
    + "\n        WITH e, p, " + effective_state_cypher("e", "p") + " AS effective_state\n"
)

# The raw columns `effective_processing_row` needs, returned with every projected list.
_SKIP_COLUMNS_CYPHER = (
    "e.processing_state AS processing_state,\n"
    "            e.processing_substage AS processing_substage,\n"
    "            e.extraction_skipped_for AS extraction_skipped_for,\n"
    "            "
    + skip_projection_map_cypher("p").replace(
        "processing_error: p.processing_error", "processing_error: null"
    )
    + " AS skip_projection,\n"
)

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


@graph_operations("explorer")
class Neo4jExplorerRepository:
    """Read-only explorer queries over the Neo4j memory graph."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def recent_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (e:Episodic)
            """ + row_erasure_gate_cypher("e", "e") + """
            WITH e ORDER BY e.created_at DESC LIMIT $limit
            """ + skip_projection_lookup_cypher("e", "p") + """
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                toString(e.created_at) AS created_at,
                left(coalesce(e.content, ''), 140) AS preview,
                coalesce(""" + projected_field_cypher("enriched_nodes_touched", "e", "p") + """, 0) AS nodes_touched,
                coalesce(""" + projected_field_cypher("enriched_edges_touched", "e", "p") + """, 0) AS edges_touched
            ORDER BY e.created_at DESC
            """,
            params={"limit": limit},
        )

    # A verbatim-skipped client is READY before the projection that extracts it is; the lists below
    # REPORT status, so they follow domain.verbatim_skip_status.effective_processing_row. The Cypher
    # below only decides MEMBERSHIP (which rows) -- the columns shown come from `_project_status_rows`,
    # which runs the same rule in Python, so a row's badge and its stage, progress, steps and
    # completion time always describe the same episode.
    def queued_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE (e.processing_state IN ['PENDING', 'ENRICHING']
               OR (e.processing_state = 'READY' AND e.processing_substage = 'verbatim_skipped'))
              AND """ + menhir_queue_episode_cypher("e") + """
            """ + row_erasure_gate_cypher("e", "e") + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state IN ['PENDING', 'ENRICHING']
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """ + _SKIP_COLUMNS_CYPHER + """
                e.processing_stage AS processing_stage,
                coalesce(toFloat(e.processing_progress), 0.0) AS processing_progress,
                coalesce(toInteger(e.processing_steps_total), 0) AS processing_steps_total,
                coalesce(toInteger(e.processing_steps_completed), 0) AS processing_steps_completed,
                coalesce(toInteger(e.processing_llm_tasks_attempt), 0) AS processing_llm_tasks_attempt,
                coalesce(toInteger(e.processing_llm_tasks_total), 0) AS processing_llm_tasks_total,
                toString(e.processing_llm_last_task_at) AS processing_llm_last_task_at,
                coalesce(toInteger(e.processing_attempts), 0) AS processing_attempts,
                toString(coalesce(e.processing_started_at, e.queued_at, e.created_at)) AS queued_at,
                toString(e.processing_heartbeat_at) AS processing_heartbeat_at,
                e.processing_error AS processing_error,
                left(coalesce(e.content, ''), 140) AS preview
            ORDER BY coalesce(e.processing_started_at, e.queued_at, e.created_at) ASC
            LIMIT $limit
            """,
            params={"limit": limit},
        )
        return _project_status_rows(fill_projection_errors(self._repo, rows))

    def failed_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        return self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state = 'FAILED'
              AND """ + menhir_queue_episode_cypher("e") + """
            """ + row_erasure_gate_cypher("e", "e") + """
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
            ORDER BY coalesce(e.processing_completed_at, e.processing_started_at, e.queued_at, e.created_at) DESC
            LIMIT $limit
            """,
            params={"limit": limit},
        )

    def recovered_episodes(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (e:Episodic)
            WHERE e.processing_state = 'READY' AND toInteger(e.processing_attempts) > 1
              AND """ + menhir_queue_episode_cypher("e") + """
            """ + row_erasure_gate_cypher("e", "e") + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state = 'READY'
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """ + _SKIP_COLUMNS_CYPHER + """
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
            WHERE e.processing_state = 'READY' AND coalesce(toInteger(e.processing_attempts), 0) <= 1
              AND """ + menhir_queue_episode_cypher("e") + """
            """ + row_erasure_gate_cypher("e", "e") + _EFFECTIVE_STATE_CYPHER + """
            WHERE effective_state = 'READY'
            RETURN
                e.uuid AS uuid,
                coalesce(e.name, e.uuid) AS name,
                e.session_id AS session_id,
                e.source AS source,
                """ + _SKIP_COLUMNS_CYPHER + """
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
            """ + row_erasure_gate_cypher("n", "n") + """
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
            """ + row_erasure_gate_cypher("n", "n") + """
            RETURN n.uuid AS uuid, n.name AS name, n.content AS content, n.source AS source,
                   n.candidate_revision AS candidate_revision,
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
            """ + row_erasure_gate_cypher("n", "n") + """
            RETURN
                n.uuid AS uuid,
                coalesce(n.name, n.uuid) AS name,
                n.scope AS scope,
                n.session_id AS session_id,
                n.source AS source,
                coalesce(n.user_flagged, false) AS user_flagged,
                toString(n.last_accessed) AS last_accessed,
                COUNT { (n)-[]-() } AS connection_count,
                left(coalesce(n.summary, ''), 80) AS summary_preview
            ORDER BY connection_count DESC, coalesce(n.user_flagged, false) DESC, n.name ASC
            LIMIT $limit
            """,
            params={"search_term": query.strip(), "limit": limit},
        )

    def node_detail(self, uuid: str) -> dict[str, Any] | None:
        return fetch_node_detail(self._repo, uuid, skip_lookup=skip_projection_lookup_cypher)

    def session_detail(self, session_id: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (n)
            WHERE n.session_id = $session_id
            """ + row_erasure_gate_cypher("n", "n") + """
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
        return fetch_graph_elements(self._repo, uuid, depth)

    def session_graph_elements(self, session_id: str) -> dict[str, list[dict[str, Any]]]:
        return fetch_session_graph_elements(self._repo, session_id)
