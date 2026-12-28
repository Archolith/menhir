"""Read-only guard fragments for bootstrap pins and recent startup context."""

from menhir.domain.namespace import verified_memory_scope_cypher
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_fence_cypher import ERASURE_MARKER_LABEL

STARTUP_READ_CLOCK = "startup_read_now"


def startup_memory_effective_cypher(variable: str, *, dialect: CypherDialect) -> str:
    """Undated memories still qualify; do not substitute a creation/recency timestamp."""
    now = dialect.now(STARTUP_READ_CLOCK)
    valid_at = dialect.range_operand(f"{variable}.valid_at")
    return (
        f"NOT coalesce({variable}.activation_pending, false) "
        f"AND NOT coalesce({variable}.rederive_pending, false) "
        f"AND ({variable}.valid_at IS NULL OR {variable}.valid_at = '' "
        f"OR {valid_at} <= {now})"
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
