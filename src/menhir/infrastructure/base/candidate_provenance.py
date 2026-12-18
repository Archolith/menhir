"""Shared read-side admission for frontier candidate provenance."""

from __future__ import annotations

from menhir.domain.namespace import (
    TenancyScheme,
    same_memory_scope_cypher,
    verified_memory_scope_cypher,
)
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher, entity_read_fence_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import marker_native_match_cypher


def _episode_contributor_cypher(var: str) -> str:
    return (
        f"{entity_not_withheld_cypher(var)} "
        f"AND NOT coalesce({var}.memory_retired, false) "
        f"AND coalesce({var}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND coalesce({var}.freshness, 'ACTIVE') <> 'GONE' "
        f"AND NOT coalesce({var}.processing_state, '') IN ['PENDING', 'ENRICHING', 'FAILED']"
    )


def candidate_provenance_admission_cypher(dialect: CypherDialect) -> str:
    """Fence contributors without dropping unrelated provenance or the candidate itself.

    The candidate's same-silo fence also covers its scoped episode and turn contributors.
    The optional matches keep an explicitly absent receipt/turn distinct from a live one.
    An unavailable projected turn is never treated as directly observed user evidence.
    """
    return f"""
        MATCH (n:Entity) WHERE n.uuid IN $uuids
          AND {verified_memory_scope_cypher("n")}
          AND {entity_not_withheld_cypher("n")}
        {entity_read_fence_cypher("n")}
        OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
          WHERE {same_memory_scope_cypher("n", "epi", dialect=dialect)}
            AND {_episode_contributor_cypher("epi")}
        {marker_native_match_cypher("epi", "_epi_marker")}
        WITH n, CASE WHEN _epi_marker IS NULL THEN epi END AS epi
        OPTIONAL MATCH (q:Episodic)
          WHERE q.resolved_episode_uuid = epi.uuid
            AND q.evidence_projection_of IS NOT NULL
            AND {same_memory_scope_cypher("epi", "q", dialect=dialect)}
        {marker_native_match_cypher("q", "_receipt_marker")}
        WITH n, epi,
             coalesce(epi.evidence_projection_of, q.evidence_projection_of) AS projection_turn_id,
             q IS NOT NULL AND (_receipt_marker IS NOT NULL OR NOT ({_episode_contributor_cypher("q")}))
                 AS receipt_withheld
        OPTIONAL MATCH (t:TurnEvidence {{turn_id: projection_turn_id}})
          WHERE {same_memory_scope_cypher("n", "t", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            AND {entity_not_withheld_cypher("t")}
            AND NOT coalesce(t.memory_retired, false)
        {marker_native_match_cypher("t", "_turn_marker", id_prop="turn_id")}
        WITH n, collect(DISTINCT CASE
           WHEN receipt_withheld THEN null
           WHEN (coalesce(epi.is_evidence_projection, false) OR projection_turn_id IS NOT NULL)
                AND (t IS NULL OR _turn_marker IS NOT NULL
                     OR replace(toLower(trim(coalesce(t.source_kind, ''))), '-', '_') = 'agent_quoted')
           THEN 'agent_quoted'
           ELSE epi.source
         END) AS episode_sources
        OPTIONAL MATCH (n)-[supported_by]->(ev:Evidence)
          WHERE type(supported_by) = $supported_by_type
            AND coalesce(n.is_artifact, false)
            AND n.artifact_id IS NOT NULL AND n.artifact_id <> ''
            AND ev.artifact_id = n.artifact_id
            AND ((ev.namespace IS NULL AND ev.group_id IS NULL)
                 OR {same_memory_scope_cypher("n", "ev", dialect=dialect)})
            AND {entity_not_withheld_cypher("ev")}
            AND NOT coalesce(ev.memory_retired, false)
        {marker_native_match_cypher("ev", "_evidence_marker")}
        WITH n, episode_sources,
             collect(DISTINCT CASE WHEN _evidence_marker IS NULL THEN ev[$evidence_kind_key] END)
                 AS evidence_node_kinds
        """
