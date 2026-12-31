"""Shared read-side admission for frontier candidate provenance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from menhir.domain.namespace import (
    TenancyScheme,
    same_memory_scope_cypher,
    verified_memory_scope_cypher,
)
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher, entity_read_fence_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import ERASURE_MARKER_LABEL


def ends_later_from_day() -> str:
    """The earliest day a fact that still holds can end on, as ``YYYY-MM-DD``.

    A coarse filter for the query. One day early, so a stored UTC offset cannot hide a fact;
    ``holds_until_change`` makes the exact comparison.
    """
    return (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()


def _episode_contributor_cypher(var: str) -> str:
    return (
        f"{entity_not_withheld_cypher(var)} "
        f"AND NOT {stored_memory_retired_cypher(var)} "
        f"AND coalesce({var}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND coalesce({var}.freshness, 'ACTIVE') <> 'GONE' "
        f"AND NOT coalesce({var}.processing_state, '') IN ['PENDING', 'ENRICHING', 'FAILED']"
    )


def _optional_contributor_marker_cypher(subject_id: str, marker: str) -> str:
    """Join a projected nullable ID, not an optional node property in a pattern map.

    Falkor can evaluate pattern-map property references without the optional node's record.
    A scalar carried across WITH still permits the OUTER join when the contributor is absent.
    """
    return f"OPTIONAL MATCH ({marker}:{ERASURE_MARKER_LABEL}) WHERE {marker}.subject_uuid = {subject_id}"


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
        WITH n, epi, epi.uuid AS episode_uuid
        {_optional_contributor_marker_cypher("episode_uuid", "_epi_marker")}
        WITH n, CASE WHEN _epi_marker IS NULL THEN epi END AS epi,
             CASE WHEN _epi_marker IS NULL THEN episode_uuid END AS episode_uuid
        OPTIONAL MATCH (q:Episodic)
          WHERE q.resolved_episode_uuid = episode_uuid
            AND q.evidence_projection_of IS NOT NULL
            AND {same_memory_scope_cypher("epi", "q", dialect=dialect)}
        WITH n, epi.source AS episode_source, coalesce(epi.is_evidence_projection, false) AS episode_projected,
             q.uuid AS receipt_uuid,
             coalesce(epi.evidence_projection_of, q.evidence_projection_of) AS projection_turn_id,
             q IS NOT NULL AND NOT ({_episode_contributor_cypher("q")}) AS receipt_inactive
        {_optional_contributor_marker_cypher("receipt_uuid", "_receipt_marker")}
        OPTIONAL MATCH (t:TurnEvidence)
          WHERE t.turn_id = projection_turn_id
            AND {same_memory_scope_cypher("n", "t", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            AND {entity_not_withheld_cypher("t")}
            AND NOT {stored_memory_retired_cypher("t")}
        WITH n, episode_source, episode_projected, projection_turn_id, receipt_inactive, _receipt_marker,
             t.turn_id AS turn_marker_id, t IS NULL AS turn_missing, t.source_kind AS turn_source_kind
        {_optional_contributor_marker_cypher("turn_marker_id", "_turn_marker")}
        WITH n, collect(DISTINCT CASE
           WHEN receipt_inactive OR _receipt_marker IS NOT NULL THEN null
           WHEN (episode_projected OR projection_turn_id IS NOT NULL)
                AND (turn_missing OR _turn_marker IS NOT NULL
                     OR replace(toLower(trim(coalesce(turn_source_kind, ''))), '-', '_') = 'agent_quoted')
           THEN 'agent_quoted'
           ELSE episode_source
         END) AS episode_sources
        OPTIONAL MATCH (n)-[supported_by]->(ev:Evidence)
          WHERE type(supported_by) = $supported_by_type
            AND coalesce(n.is_artifact, false)
            AND n.artifact_id IS NOT NULL AND n.artifact_id <> ''
            AND ev.artifact_id = n.artifact_id
            AND ((ev.namespace IS NULL AND ev.group_id IS NULL)
                 OR {same_memory_scope_cypher("n", "ev", dialect=dialect)})
            AND {entity_not_withheld_cypher("ev")}
            AND NOT {stored_memory_retired_cypher("ev")}
        WITH n, episode_sources, ev.uuid AS evidence_uuid, ev[$evidence_kind_key] AS evidence_kind
        {_optional_contributor_marker_cypher("evidence_uuid", "_evidence_marker")}
        WITH n, episode_sources,
             collect(DISTINCT CASE WHEN _evidence_marker IS NULL THEN evidence_kind END)
                 AS evidence_node_kinds
        """
