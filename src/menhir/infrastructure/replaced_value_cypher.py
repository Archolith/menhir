"""Cypher shared by the reads that compare a stated value with its slot's current one (#1252, #1672)."""

from __future__ import annotations

from menhir.domain.assertion_operations import SETS_VALUE_OPS_CYPHER
from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher, verified_memory_scope_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.scalar_read_guards import (
    SCALAR_ERASURE_CLEAR,
    scalar_assertion_erasure_gate,
    scalar_assertion_visible,
    scalar_effective_by_cutoff,
    scalar_erasure_lookups,
    scalar_source_lookup,
    scalar_view_visible,
)

__all__ = ["REPLACED_VALUE_FIELDS", "replaced_value_match_cypher"]


def _structural_suppression_anchor(assertion: str) -> str:
    """An eligible stored setter for the same slot as candidate assertion ``c``."""
    return f"""
        {tenant_scope_cypher(assertion, scheme=TenancyScheme.NAMESPACE_PROPERTY)}
        AND NOT coalesce({assertion}.binding_pending, false)
        AND NOT coalesce({assertion}.activation_pending, false)
        AND NOT coalesce({assertion}.superseded, false)
        AND {assertion}.operation IN {SETS_VALUE_OPS_CYPHER}
        AND {assertion}.subject_uuid = c.subject_uuid AND {assertion}.attribute = c.attribute
        AND coalesce({assertion}.scope, '') = coalesce(c.scope, '')
        AND {assertion}.value_kind = c.value_kind AND coalesce({assertion}.unit, '') = coalesce(c.unit, '')
    """


#: What a replaced-value read returns about assertion ``c`` once `replaced_value_match_cypher` matched it.
REPLACED_VALUE_FIELDS = """
    c.subject_uuid AS subject_uuid,
    coalesce(c.subject_display, '') AS subject_display,
    coalesce(c.stated_span, '') AS stale_span,
    c.attribute AS attribute, coalesce(c.scope, '') AS scope,
    c.value_kind AS value_kind, coalesce(c.unit, '') AS unit,
    lv AS view_value, lva AS view_valid_at, lt AS evidence_tier,
    true AS view_current, (view_count = 1) AS is_sole_current,
    current_value, current_display, current_valid_at, current_basis, current_view_uuid,
    c.value_json AS stale_value, toString(c.valid_at) AS stale_valid_at
"""


def replaced_value_match_cypher(dialect: CypherDialect, *, carry: str, only_later: bool = False) -> str:
    """Keep assertion ``c`` only while its slot has one readable current View and one latest setter.

    ``carry`` is the caller's own variable, kept beside ``c``. See `suppressible_provenance` for why.
    ``only_later`` drops a ``c`` that the View itself was built from before the latest setter is looked
    up, which reads every value stated about the subject.
    """
    later = "AND current_valid_at <> toString(c.valid_at)" if only_later else ""
    return f"""
            CALL {{
                WITH c
                MATCH (v:Entity {{view_kind: 'scalar_state',
                                 view_subject_uuid: c.subject_uuid}})
                WHERE {tenant_scope_cypher("v", scheme=TenancyScheme.GRAPHITI_GROUP)}
                  AND {verified_memory_scope_cypher("v")}
                  AND v.ss_attribute = c.attribute
                  AND coalesce(v.ss_scope, '') = coalesce(c.scope, '')
                  AND v.ss_kind = c.value_kind
                  AND coalesce(v.ss_unit, '') = coalesce(c.unit, '')
                  AND coalesce(v.view_current, true)
                {scalar_erasure_lookups("v")}
                RETURN count(DISTINCT v) AS view_count,
                       count(DISTINCT CASE WHEN {scalar_view_visible("v")} AND {SCALAR_ERASURE_CLEAR}
                                           THEN v END) AS eligible_view_count,
                       max(v.ss_value) AS current_value, max(v.ss_display) AS current_display,
                       max(toString(v.valid_at)) AS current_valid_at,
                       max(v['scalar_basis']) AS current_basis, max(v.uuid) AS current_view_uuid
            }}
            WITH {carry}, c, view_count, eligible_view_count,
                 current_value, current_display, current_valid_at, current_basis, current_view_uuid
            WHERE view_count = 1 AND eligible_view_count = 1 {later}
            CALL {{
                WITH c
                CALL {{
                    WITH c
                    MATCH (a:TypedAssertion)
                    WHERE {_structural_suppression_anchor("a")}
                    {scalar_effective_by_cutoff(dialect, bindings="c, a")}
                    WITH a ORDER BY a.valid_at DESC, coalesce(toString(a.learned_at), '') DESC,
                            coalesce(a.assertion_id, '') DESC LIMIT 1
                    RETURN collect(a) AS selected_anchors
                }}
                // Freeze the one structurally ranked winner before applying visibility.
                // A property filter must not be pushed into the ranking on either engine.
                WITH c, selected_anchors[0] AS a
                WHERE a IS NOT NULL AND {scalar_assertion_visible("a")}
                {scalar_assertion_erasure_gate("a", "c, a")}
                {scalar_source_lookup(dialect)}
                WITH c, a, turn, episode
                WHERE a.value_json IS NOT NULL AND (turn IS NOT NULL OR episode IS NOT NULL)
                CALL {{
                    WITH c, a
                    MATCH (peer:TypedAssertion)
                    WHERE {_structural_suppression_anchor("peer")}
                      AND peer.valid_at = a.valid_at
                      AND (peer.value_json IS NULL OR peer.value_json <> a.value_json)
                    WITH peer LIMIT 1
                    RETURN count(peer) AS conflicting_peers
                }}
                WITH a, conflicting_peers WHERE conflicting_peers = 0
                RETURN a.value_json AS lv, toString(a.valid_at) AS lva,
                       coalesce(a.evidence_tier, '') AS lt
            }}
            """
