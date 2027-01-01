"""Read-only guard fragments for bootstrap pins and recent startup context."""

from menhir.domain.namespace import verified_memory_scope_cypher
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import ERASURE_MARKER_LABEL

STARTUP_READ_CLOCK = "startup_read_now"


def startup_memory_effective_cypher(variable: str, *, dialect: CypherDialect) -> str:
    """Undated memories still qualify; do not substitute a creation/recency timestamp."""
    now = dialect.now(STARTUP_READ_CLOCK)
    return (
        f"NOT coalesce({variable}.activation_pending, false) "
        f"AND NOT coalesce({variable}.rederive_pending, false) "
        f"AND ({variable}.valid_at IS NULL OR {variable}.valid_at = '' "
        f"OR {variable}.valid_at <= {now})"
    )


#: ``services.evidence_projection`` names a captured message ``evidence-projection-<turn uuid>``, and
#: its Graphiti copy keeps that name.
EVIDENCE_PROJECTION_NAME_PREFIX = "evidence-projection-"
_EVIDENCE_PROJECTION_NAME_LENGTH = len(EVIDENCE_PROJECTION_NAME_PREFIX) + 36


def startup_queue_twin_drop_cypher() -> str:
    """Drop a row that has an erased or captured-message queue twin.

    Follows :func:`startup_queue_twin_erasure_cypher` (needs ``n``, ``_q``, ``_qerased``). A row
    is dropped when any same-tenant queue twin is erased, or is an evidence projection (the
    row is then the Graphiti copy of a captured chat message). A retry can leave such a copy with
    no queue node linking it, so a copy is also recognised by its name. Aggregates per ``n`` and
    filters before any later LIMIT, so dropped rows never take a page slot. No existence subquery:
    FalkorDB mis-evaluates those when they compare against another node.
    """
    return (
        "WITH n, max(CASE WHEN _qerased THEN 1 ELSE 0 END) AS _erased_twins, "
        "max(CASE WHEN coalesce(_q.is_evidence_projection, false) THEN 1 ELSE 0 END) "
        "AS _projection_twins "
        "WHERE _erased_twins = 0 AND _projection_twins = 0 "
        f"AND NOT (n:Episodic AND coalesce(n.name, '') STARTS WITH '{EVIDENCE_PROJECTION_NAME_PREFIX}' "
        f"AND size(n.name) = {_EVIDENCE_PROJECTION_NAME_LENGTH})"
    )


def startup_queue_twin_erasure_cypher() -> str:
    """Project same-owned queue twins and their erase status without reading their content."""
    return (
        "OPTIONAL MATCH (_q:Episodic) "
        "WHERE n:Episodic AND _q.resolved_episode_uuid = n.uuid "
        f"AND {verified_memory_scope_cypher('_q')} "
        f"AND ({same_tenant_cypher('_q', 'n')}) "
        "WITH n, _q, _q.uuid AS _qid "
        f"OPTIONAL MATCH (_qem:{ERASURE_MARKER_LABEL}) WHERE _qem.subject_uuid = _qid "
        "WITH n, _q, _qid, (_qem IS NOT NULL OR "
        "CASE WHEN _qid IS NULL THEN false ELSE (_q.erased_at IS NOT NULL "
        "OR coalesce(_q.processing_substage, '') = 'deleted_by_user') END) AS _qerased"
    )
