"""The candidate-approval saga's three statements: read, claim and fail.

Spec ``spec-e3c1.md``. Approving a structured candidate is a saga: the approver *claims* the
candidate (``pending``/``failed`` -> ``binding``) with a fresh ``approval_token``, the write path
(:func:`menhir.infrastructure.candidate_write_repository.write_approved_candidate`) then flips it
to ``done`` under the erasure copy fence, and a claim that cannot finish is *failed* back to
``failed`` with an error code so the next attempt can claim it again.

Each function is ONE statement, so the transition is atomic on both engines. The statements are
rendered per dialect by the private builders below, the way ``candidate_write_repository`` renders
its own: Neo4j takes the throwaway-property review lock (``_REVIEW_LOCK`` in
``candidate_repository``) and re-checks the state under it, because Neo4j does not re-check a
``WHERE`` after a later write waits for the lock; FalkorDBLite is an embedded store whose writes
are serialized per process, so it has no lock and keeps the same checks in its first ``WHERE``.

The subject guard on the claim is the E3b guard set (tenant scope, ``SESSION``/``PERSISTENT``
scope, not ``GONE``, not a derived view, not structural memory), renamed from ``n`` to ``s``: a
claim never binds a candidate to a subject that is not an ordinary memory entity.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.namespace import (
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.candidate_repository import _REVIEW_LOCK, _with_structured
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for

__all__ = [
    "claim_candidate_approval",
    "fail_candidate_approval",
    "pending_candidate_assertion_ids",
    "read_candidate_approval",
]

#: The approval fields every statement returns, with the same aliases as the read.
_APPROVAL_FIELDS = """
    n.scope AS scope,
    n.approval_state AS approval_state,
    n.approval_token AS approval_token,
    n.approval_subject_uuid AS approval_subject_uuid,
    n.approval_erasure_epoch AS approval_erasure_epoch,
    n.approval_tier AS approval_tier,
    n.approval_started_at AS approval_started_at,
    n.approval_error AS approval_error,
    n.approval_attempts AS approval_attempts"""


def _subject_guards() -> str:
    """The E3b subject guards, renamed from ``n`` to ``s`` for the claim's subject match."""
    return f"""{tenant_scope_cypher("s")}
  AND coalesce(s.scope, 'PERSISTENT') IN ['SESSION', 'PERSISTENT']
  AND coalesce(s.freshness, 'ACTIVE') <> 'GONE'
  AND {non_derived_view_cypher("s")}
  AND {non_structural_memory_cypher("s")}"""


def _claim_cypher(dialect: CypherDialect) -> str:
    """The claim statement: ``pending``/``failed`` -> ``binding``, in ONE statement.

    On Neo4j the review lock is taken between the candidate match and the state re-check, so a
    claim queued behind another review transition reads the state under the lock. On FalkorDB the
    same checks sit in the first ``WHERE`` (no lock: writes are serialized per process).
    """
    if dialect.native:
        candidate_guard = """WHERE n.scope = 'CANDIDATE'
  AND n.candidate_structured IS NOT NULL
  AND coalesce(n.approval_state, 'pending') IN ['pending', 'failed']
  AND {tenant}""".format(tenant=tenant_scope_cypher("n"))
        lock = ""
    else:
        candidate_guard = f"WHERE {tenant_scope_cypher('n')}"
        lock = f"""{_REVIEW_LOCK}
            AND n.candidate_structured IS NOT NULL
            AND coalesce(n.approval_state, 'pending') IN ['pending', 'failed']
            """
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{candidate_guard}
{lock}MATCH (s:Entity {{uuid: $subject_uuid}})
WHERE {_subject_guards()}
OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
WITH n, coalesce(f.erasure_epoch, 0) AS epoch
SET n.approval_state = 'binding',
    n.approval_token = $token,
    n.approval_subject_uuid = $subject_uuid,
    n.approval_erasure_epoch = epoch,
    n.approval_tier = $tier,
    n.approval_started_at = $started_at,
    n.approval_error = null,
    n.approval_attempts = coalesce(n.approval_attempts, 0) + 1
RETURN {_APPROVAL_FIELDS}
"""


def _fail_cypher(dialect: CypherDialect) -> str:
    """The fail statement: a ``binding`` claim with this token -> ``failed`` with ``$code``."""
    if dialect.native:
        candidate_guard = """WHERE n.scope = 'CANDIDATE'
  AND n.approval_state = 'binding'
  AND n.approval_token = $token
  AND {tenant}""".format(tenant=tenant_scope_cypher("n"))
        lock = ""
    else:
        candidate_guard = f"WHERE {tenant_scope_cypher('n')}"
        lock = f"""{_REVIEW_LOCK}
            AND n.approval_state = 'binding'
            AND n.approval_token = $token
            """
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{candidate_guard}
{lock}SET n.approval_state = 'failed',
    n.approval_error = $code
RETURN count(n) AS failed
"""


def _read_cypher() -> str:
    """The read statement: the approval fields plus the structured payload, no scope filter."""
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
WHERE {tenant_scope_cypher("n")}
RETURN {_APPROVAL_FIELDS},
    coalesce(n.namespace, n.group_id) AS namespace,
    n.candidate_structured AS structured_json
"""


#: The pending-assertion read: the candidate's turn evidence and the assertions it founds.
_PENDING_ASSERTIONS_CYPHER = """
MATCH (t:TurnEvidence {session_id: $session_id})-[:FOUNDS]->(a:TypedAssertion)
WHERE coalesce(a.projection_pending, false) = true
RETURN a.assertion_id AS assertion_id
"""


def read_candidate_approval(
    neo4j: Any, *, uuid: str, namespace: str | None
) -> dict[str, Any] | None:
    """Read a candidate's approval fields, or None when the uuid matches nothing.

    No scope filter: the saga reads the candidate in whatever state it is in (a ``done``
    candidate is read back too). The row goes through ``_with_structured``, so the stored
    ``candidate_structured`` JSON comes back parsed as ``structured``.
    """
    rows = neo4j.execute(
        _read_cypher(),
        {"uuid": uuid, **tenant_scope_params(namespace)},
    )
    if not rows:
        return None
    return _with_structured(dict(rows[0]))


def claim_candidate_approval(
    neo4j: Any,
    *,
    uuid: str,
    namespace: str | None,
    subject_uuid: str,
    token: str,
    tier: str,
    started_at: str,
) -> dict[str, Any] | None:
    """Claim a structured candidate for approval: ``pending``/``failed`` -> ``binding``.

    ONE statement. Returns the stored approval fields, or None when nothing matched (a wrong
    state, a non-structured candidate, a missing or guarded-away subject). The erasure epoch is
    read from the namespace's ``EvidenceNamespaceFence`` in the same statement, so the claim
    records the epoch it was made under.
    """
    dialect = dialect_for(neo4j)
    rows = neo4j.execute(
        _claim_cypher(dialect),
        {
            "uuid": uuid,
            "subject_uuid": subject_uuid,
            "token": token,
            "tier": tier,
            "started_at": started_at,
            "namespace_key": normalize_namespace(namespace),
            **tenant_scope_params(namespace),
        },
    )
    if not rows:
        return None
    return dict(rows[0])


def fail_candidate_approval(
    neo4j: Any, *, uuid: str, namespace: str | None, token: str, code: str
) -> bool:
    """Fail a ``binding`` claim back to ``failed`` with ``code``. True when one was failed.

    ONE statement, guarded on the claim's own token so a stale attempt cannot fail a newer
    claim's binding.
    """
    dialect = dialect_for(neo4j)
    rows = neo4j.execute(
        _fail_cypher(dialect),
        {
            "uuid": uuid,
            "token": token,
            "code": code,
            **tenant_scope_params(namespace),
        },
    )
    return bool(rows and int(rows[0].get("failed", 0)) > 0)


def pending_candidate_assertion_ids(
    neo4j: Any, *, uuid: str, namespace: str | None
) -> list[str]:
    """The assertion ids a candidate's turn evidence founds that are still pending projection.

    ONE read statement: the candidate's ``TurnEvidence`` (keyed ``candidate:<uuid>``) is walked
    to the ``TypedAssertion`` nodes it ``FOUNDS``, keeping only those whose
    ``projection_pending`` flag is true. Rows without an ``assertion_id`` are skipped.
    """
    rows = neo4j.execute(
        _PENDING_ASSERTIONS_CYPHER,
        {"session_id": f"candidate:{uuid}"},
    )
    return [str(row["assertion_id"]) for row in rows if row.get("assertion_id") is not None]
