"""Session entities, promotion, deletion, and TTL expiry.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.recall_visibility import memory_removed_cypher
from menhir.domain.retention import canonical_tenant_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.saga_timeout import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_future, falkor_now
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _reTAINING_view_optional, _harmful_allowed_scalar, _lifecycle_mutation_protection_scalar,
)


def fetch_session_entities_falkor(
    repo: Any,
    *,
    session_id: str | None = None,
    max_age_hours: float = 0,
    leave_out_erasing: bool = False,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    clauses = [
        "n.scope = 'SESSION'", f"NOT {memory_removed_cypher('n')}", non_derived_view_cypher("n"),
    ]
    if session_id is not None:
        clauses.append("n.session_id = $session_id")
        params["session_id"] = session_id
    if max_age_hours > 0:
        clauses.append("n.created_at IS NOT NULL AND n.created_at < $cutoff")
        params["cutoff"] = falkor_cutoff(hours=max_age_hours)
    gate = row_erasure_gate_cypher("n", "n") if leave_out_erasing else ""
    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE {" AND ".join(clauses)}
        {gate}{_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_lifecycle_mutation_protection_scalar("n")}) AS _lifecycle_ok
        WHERE _rv_cnt = 0 AND _lifecycle_ok
        RETURN n.uuid AS uuid,
               n.name AS name,
               n.content AS content,
               n.summary AS summary,
               n.type AS type,
               n.sharpness AS sharpness,
               n.user_flagged AS user_flagged,
               n.session_id AS session_id,
               {canonical_tenant_cypher("n")} AS namespace,
               n.created_at AS created_at,
               n.ttl_expires AS ttl_expires
        ORDER BY n.created_at ASC, n.uuid
        """,
        params=params,
    )


def promote_to_persistent_falkor(repo: Any, node_uuids: list[str]) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION'
          AND NOT {memory_removed_cypher("n")}
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, ({_lifecycle_mutation_protection_scalar("n")}) AS _lifecycle_ok
        WHERE _rv_cnt = 0 AND _lifecycle_ok
        SET n.scope = 'PERSISTENT',
            n.freshness = 'ACTIVE',
            n.promoted_at = $now,
            n.ttl_expires = null
        RETURN collect(n.uuid) AS promoted_uuids
        """,
        params={"uuids": node_uuids, "now": falkor_now()},
    )
    return [str(u) for u in (rows[0].get("promoted_uuids") or [])] if rows else []


def delete_session_nodes_falkor(repo: Any, node_uuids: list[str]) -> int:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION'
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        DETACH DELETE n
        RETURN count(n) AS deleted
        """,
        params={"uuids": node_uuids},
        timeout_s=SAGA_MUTATION_TIMEOUT_S,
    )
    return int(rows[0].get("deleted", 0)) if rows else 0


def delete_entities_returning_uuids_falkor(
    repo: Any,
    node_uuids: list[str],
    *,
    require_scope: str | None = None,
    protect_retention: bool = False,
    require_expired_ttl: bool = False,
) -> list[str]:
    clauses = ["n.uuid IN $uuids"]
    params: dict[str, Any] = {"uuids": node_uuids}
    if require_scope:
        clauses.append("n.scope = $scope")
        params["scope"] = require_scope
    if require_expired_ttl:
        clauses.append("n.ttl_expires IS NOT NULL AND n.ttl_expires < $now")
        params["now"] = falkor_now()
    protection_expr = (
        _harmful_allowed_scalar("n") if protect_retention else non_derived_view_cypher("n")
    )
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE {" AND ".join(clauses)}
        WITH n, ({protection_expr}) AS _prot_ok
        WHERE _prot_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        WITH collect(n) AS doomed, collect(n.uuid) AS deleted_uuids
        FOREACH (d IN doomed | DETACH DELETE d)
        RETURN deleted_uuids
        """,
        params=params,
        timeout_s=SAGA_MUTATION_TIMEOUT_S,
    )
    return [str(u) for u in (rows[0].get("deleted_uuids") or [])] if rows else []


def newly_unreferenced_evidence_falkor(repo: Any, node_uuids: list[str]) -> list[str]:
    rows = repo.execute(
        """
        MATCH (e:Evidence)<-[:SUPPORTED_BY]-(n:Entity)
        WHERE n.uuid IN $uuids
        WITH e, collect(DISTINCT n.uuid) AS doomed_refs
        MATCH (e)<-[:SUPPORTED_BY]-(other:Entity)
        WITH e, doomed_refs, collect(DISTINCT other.uuid) AS all_refs
        WHERE size([x IN all_refs WHERE NOT (x IN doomed_refs)]) = 0
        RETURN collect(DISTINCT e.uuid) AS orphaned
        """,
        params={"uuids": node_uuids},
    )
    return [str(u) for u in (rows[0].get("orphaned") or [])] if rows else []


def set_demote_ttl_falkor(repo: Any, node_uuids: list[str], ttl_days: int) -> list[str]:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid IN $uuids AND n.scope = 'SESSION' AND n.ttl_expires IS NULL
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        SET n.ttl_expires = $expires
        RETURN collect(n.uuid) AS newly_demoted_uuids
        """,
        params={"uuids": node_uuids, "expires": falkor_future(days=ttl_days)},
    )
    return [str(u) for u in (rows[0].get("newly_demoted_uuids") or [])] if rows else []


def fetch_ttl_expired_session_uuids_falkor(
    repo: Any, *, session_id: str | None = None
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"now": falkor_now()}
    sess_clause = "AND n.session_id = $session_id" if session_id is not None else ""
    if session_id is not None:
        params["session_id"] = session_id
    return repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.scope = 'SESSION'
          AND n.ttl_expires IS NOT NULL AND n.ttl_expires < $now
          {sess_clause}
        WITH n, ({_harmful_allowed_scalar("n")}) AS _harmful_ok
        WHERE _harmful_ok
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        RETURN n.uuid AS uuid, n.name AS name, n.session_id AS session_id
        """,
        params=params,
    )
