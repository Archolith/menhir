"""Neo4j queries for read-only operator scans."""

from menhir.domain.namespace import tenant_scope_cypher
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import destructive_retention_allowed_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.erasure_fence import marker_absent_cypher
from menhir.infrastructure.memory_queries import MemoryQueryRepository


def _retire_guards(v: str) -> str:
    """The conditions `retire_memory` refuses on, for one node."""
    return f"""
    ( {non_derived_view_cypher(v)}
      AND {non_structural_memory_cypher(v)}
      AND {destructive_retention_allowed_cypher(v, native=False)}
      AND ({v}['erased_at'] IS NULL
           AND coalesce({v}.processing_substage, '') <> 'deleted_by_user'
           AND {marker_absent_cypher(v)})
      AND NOT coalesce({v}.user_flagged, false)
      AND coalesce({v}.scope, 'PERSISTENT') <> 'CANDIDATE'
      AND NOT ({v}:Episodic AND coalesce({v}.processing_state, '') IN ['PENDING', 'ENRICHING'])
    )"""


def _nomination_query() -> str:
    # retire_memory marks and guards both halves of an episode pair, so nomination does too.
    return f"""
    MATCH (n)
    WHERE (n:Entity OR n:Episodic)
      AND {tenant_scope_cypher("n")}
      AND NOT {memory_retired_cypher("n", native=False)}
      AND {_retire_guards("n")}
    {MemoryQueryRepository._EPISODE_PAIR_MATCH}
    WITH n, nodes
    WHERE all(x IN nodes WHERE {_retire_guards("x")})
    RETURN n.uuid AS uuid, [x IN nodes | x.uuid] AS pair_uuids, labels(n) AS labels, n.type AS type,
           n.content AS content, n.summary AS summary, n.name AS name,
           toString(n.created_at) AS created_at,
           ({memory_recency_cypher("n", native=False)} < datetime() - duration({{days: $idle_days}})
            AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count) AS idle,
           CASE WHEN n.target_date IS NOT NULL AND date(n.target_date) < date()
                THEN true ELSE false END AS target_date_passed
    ORDER BY {memory_recency_cypher("n", native=False)} ASC, n.uuid
    LIMIT $scan_cap
    """


NOMINATION_QUERY = _nomination_query()


# Read-only. Pages by uuid so a long scan holds no cursor and a concurrent write cannot skip rows.
SECRET_SCAN_QUERY = f"""
MATCH (n)
WHERE (n:Entity OR n:Episodic OR n:TurnEvidence OR n:Todo)
  AND n.uuid > $after
  AND {tenant_scope_cypher("n")}
RETURN n.uuid AS uuid, labels(n) AS labels, n.type AS type,
       n.content AS content, n.summary AS summary, n.name AS name,
       n.text AS text, n.diff AS diff
ORDER BY n.uuid
LIMIT $batch
"""
