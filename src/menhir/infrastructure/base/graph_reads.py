"""Cypher reads shared by the graph backends."""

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

PRECEDING_TURN_QUERY = """
MATCH (current:TurnEvidence {turn_id: $turn_id})
WHERE current.session_id IS NOT NULL
      AND current.recorded_at IS NOT NULL
      AND CASE WHEN trim(coalesce(current.namespace, '')) = '' THEN 'default'
               ELSE trim(current.namespace) END = $namespace
MATCH (prior:TurnEvidence)
WHERE CASE WHEN trim(coalesce(prior.namespace, '')) = '' THEN 'default'
           ELSE trim(prior.namespace) END =
      CASE WHEN trim(coalesce(current.namespace, '')) = '' THEN 'default'
           ELSE trim(current.namespace) END
      AND prior.session_id = current.session_id
      AND prior.turn_id <> current.turn_id
      AND prior.recorded_at < current.recorded_at
      AND prior.role IN ['user', 'assistant']
      AND prior.text IS NOT NULL AND trim(prior.text) <> ''
WITH prior
ORDER BY prior.recorded_at DESC, prior.turn_key DESC
LIMIT $limit
RETURN prior.turn_id AS turn_id, prior.role AS role, prior.text AS text,
       toString(prior.recorded_at) AS recorded_at
"""
