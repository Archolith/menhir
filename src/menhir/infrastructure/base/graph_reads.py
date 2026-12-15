"""Cypher reads shared by the graph backends."""

from menhir.infrastructure.erasure_fence import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
    marker_native_match_cypher,
    turn_marker_absent_cypher,
)

# The integrity audit compares stored properties across namespaces, including inconsistent rows.
CROSS_NAMESPACE_QUERY = (
    "MATCH (a) WHERE toLower(a.namespace) = $nl OR toLower(a.group_id) = $gl "
    "WITH a, CASE WHEN a.namespace IS NOT NULL AND a.group_id IS NOT NULL "
    "AND [toLower(a.namespace), toLower(a.group_id)] <> [$nl, $gl] THEN 1 ELSE 0 END AS split "
    "OPTIONAL MATCH (a)-[r]-(b) WHERE toLower(coalesce(b.namespace, $nl)) <> $nl "
    "OR toLower(coalesce(b.group_id, $gl)) <> $gl "
    "OR toLower(coalesce(r.namespace, $nl)) <> $nl "
    "OR toLower(coalesce(r.group_id, $gl)) <> $gl "
    "WITH a, split, count(r) AS crossing RETURN sum(split) + sum(crossing) AS c"
)

# The caller's `$namespace` is normalized HERE the same way a stored namespace is (blank means
# 'default', padding is trimmed): comparing the normalized node value to the raw parameter made a
# '' or padded namespace match nothing. The anchor and every prior turn must also be free of an
# ErasureMarker, and the silo must not be mid-erase (an in-flight `erasing_ops` on its fence).
PRECEDING_TURN_QUERY = f"""
MATCH (current:TurnEvidence {{turn_id: $turn_id}})
WHERE current.session_id IS NOT NULL
      AND current.recorded_at IS NOT NULL
      AND {fence_key_cypher("current")} =
          CASE WHEN trim(coalesce($namespace, '')) = '' THEN 'default'
               ELSE trim($namespace) END
      AND {turn_marker_absent_cypher("current")}
{fence_idle_match_cypher("current")}
WITH current, _ef
WHERE {fence_idle_cypher()}
MATCH (prior:TurnEvidence)
WHERE {fence_key_cypher("prior")} = {fence_key_cypher("current")}
      AND prior.session_id = current.session_id
      AND prior.turn_id <> current.turn_id
      AND prior.recorded_at < current.recorded_at
      AND prior.role IN ['user', 'assistant']
      AND prior.text IS NOT NULL AND trim(prior.text) <> ''
      AND {turn_marker_absent_cypher("prior")}
WITH prior
ORDER BY prior.recorded_at DESC, prior.turn_key DESC
LIMIT $limit
RETURN prior.turn_id AS turn_id, prior.role AS role, prior.text AS text,
       toString(prior.recorded_at) AS recorded_at
"""

# Same query for FalkorDB, which rejects the correlated `NOT EXISTS { MATCH ... }` marker subquery:
# the marker lookups are OPTIONAL MATCHes filtered with `IS NULL` instead.
PRECEDING_TURN_QUERY_FALKOR = f"""
MATCH (current:TurnEvidence {{turn_id: $turn_id}})
WHERE current.session_id IS NOT NULL
      AND current.recorded_at IS NOT NULL
      AND {fence_key_cypher("current")} =
          CASE WHEN trim(coalesce($namespace, '')) = '' THEN 'default'
               ELSE trim($namespace) END
{marker_native_match_cypher("current", "_emc", id_prop="turn_id")}
{fence_idle_match_cypher("current")}
WITH current, _emc, _ef
WHERE _emc IS NULL AND {fence_idle_cypher()}
MATCH (prior:TurnEvidence)
WHERE {fence_key_cypher("prior")} = {fence_key_cypher("current")}
      AND prior.session_id = current.session_id
      AND prior.turn_id <> current.turn_id
      AND prior.recorded_at < current.recorded_at
      AND prior.role IN ['user', 'assistant']
      AND prior.text IS NOT NULL AND trim(prior.text) <> ''
{marker_native_match_cypher("prior", "_emp", id_prop="turn_id")}
WITH prior, _emp
WHERE _emp IS NULL
WITH prior
ORDER BY prior.recorded_at DESC, prior.turn_key DESC
LIMIT $limit
RETURN prior.turn_id AS turn_id, prior.role AS role, prior.text AS text,
       toString(prior.recorded_at) AS recorded_at
"""
