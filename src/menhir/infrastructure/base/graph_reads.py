"""Cypher reads shared by the graph backends."""

from menhir.domain.namespace import verified_memory_scope_cypher
from menhir.domain.recall_visibility import memory_removed_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher_dialect import NEO4J, CypherDialect
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
    marker_native_match_cypher,
)

def entity_not_tombstoned_cypher(variable: str) -> str:
    return (
        f"{variable}.erased_at IS NULL "
        f"AND coalesce({variable}.processing_substage, '') <> 'deleted_by_user'"
    )


def entity_not_withheld_cypher(variable: str) -> str:
    """Search outputs cannot serve an erased body, stale derivation, or pending activation."""
    return (
        f"{entity_not_tombstoned_cypher(variable)} "
        f"AND coalesce({variable}.rederive_pending, false) = false "
        f"AND coalesce({variable}.activation_pending, false) = false"
    )


def entity_read_fence_cypher(variable: str) -> str:
    """Apply marker and silo erase checks inside the same bounded read."""
    return f"""
{marker_native_match_cypher(variable, "_em")}
{fence_idle_match_cypher(variable)}
WITH {variable}, _em, _ef WHERE _em IS NULL AND {fence_idle_cypher()}
"""


# ``removed`` marks a memory ``resolve_conflict`` removed (GONE). It is returned, not filtered, so
# admission stays the one shared with ``similar_count_admission_query``; the search client drops it.
ENTITY_SEARCH_ADMISSION_QUERY = f"""
MATCH (n:Entity) WHERE n.uuid IN $uuids
    AND {verified_memory_scope_cypher("n")}
    AND {entity_not_withheld_cypher("n")}
    AND {non_structural_memory_cypher("n")}
{entity_read_fence_cypher("n")}
RETURN n.uuid AS uuid, n.name AS name, toString(n.valid_at) AS valid_at,
    {memory_removed_cypher("n")} AS removed
"""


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
# The marker lookups are OPTIONAL MATCHes filtered with `IS NULL` (FalkorDB rejects the correlated
# negated-subquery form), so one query serves both engines.
def preceding_turn_query(dialect: CypherDialect) -> str:
    return f"""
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


PRECEDING_TURN_QUERY = preceding_turn_query(NEO4J)
