"""The candidate-approval saga's statements: read, claim, advance, fail, reject and list.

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

import uuid as uuidlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from menhir.domain.namespace import (
    normalize_namespace,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall_visibility import (
    default_recall_visibility_cypher,
    memory_retired_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.candidate_repository import _REVIEW_LOCK, _with_structured
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.scalar_read_guards import (
    SCALAR_SOURCE_VERIFIED_OR_ABSENT,
    scalar_assertion_erasure_gate,
    scalar_assertion_visible,
    scalar_source_lookup,
)

__all__ = [
    "abort_candidate_reject",
    "begin_candidate_reject",
    "bind_candidate_subject",
    "claim_candidate_approval",
    "claim_candidate_ingest",
    "fail_candidate_approval",
    "fetch_mention_candidates",
    "list_stuck_candidate_approvals",
    "set_candidate_episode",
    "pending_candidate_assertion_ids",
    "read_candidate_approval",
    "store_candidate_assertion_vectors",
    "unembedded_candidate_assertions",
    "MENTION_LIMIT",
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
    n.approval_attempts AS approval_attempts,
    n.approval_episode_uuid AS approval_episode_uuid,
    n.approval_episode_uuids AS approval_episode_uuids,
    n.approval_reject_token AS approval_reject_token,
    n.approval_reject_started_at AS approval_reject_started_at"""

#: The candidate's own data namespace, returned alongside the approval fields by the E3c-2
#: statements (spec R4.0: later steps use the candidate's namespace, not the caller's).
_NAMESPACE_FIELD = "coalesce(n.namespace, n.group_id) AS namespace"


class _CypherExecutor(Protocol):
    """The slice of a graph repository these approval statements run against."""

    def execute(
        self, query: str, params: Mapping[str, object] | None = None, **kwargs: object
    ) -> list[dict[str, object]]:
        """Run ``query`` with ``params`` and return the result rows."""
        ...


#: Upper bound on the entities one mention read returns. A read that returns exactly this many
#: rows may have been truncated, so the service treats it as ambiguous (review F12).
_MENTION_LIMIT = 200
MENTION_LIMIT = _MENTION_LIMIT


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
  AND coalesce(n.approval_state, 'pending') IN $allowed_from
  AND {tenant}""".format(tenant=tenant_scope_cypher("n"))
        lock = ""
    else:
        candidate_guard = f"WHERE {tenant_scope_cypher('n')}"
        lock = f"""{_REVIEW_LOCK}
            AND n.candidate_structured IS NOT NULL
            AND coalesce(n.approval_state, 'pending') IN $allowed_from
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
    """The fail statement: a ``binding``/``ingesting`` claim with this token -> ``failed``.

    Both states are listed and BOTH require the claim's own token (``approval_token = $token``),
    so ``binding`` is not loosened: a stale attempt still cannot fail a newer claim.
    """
    state_check = "(n.approval_state = 'binding' OR n.approval_state = 'ingesting')"
    if dialect.native:
        candidate_guard = """WHERE n.scope = 'CANDIDATE'
  AND {state}
  AND n.approval_token = $token
  AND {tenant}""".format(state=state_check, tenant=tenant_scope_cypher("n"))
        lock = ""
    else:
        candidate_guard = f"WHERE {tenant_scope_cypher('n')}"
        lock = f"""{_REVIEW_LOCK}
            AND {state_check}
            AND n.approval_token = $token
            """
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{candidate_guard}
{lock}SET n.approval_state = 'failed',
    n.approval_error = $code
RETURN count(n) AS failed
"""


def _guarded_match(dialect: CypherDialect, checks: str) -> tuple[str, str]:
    """The candidate match guard and (Neo4j only) the review lock + re-check for ``checks``.

    ``checks`` is a boolean Cypher fragment over ``n`` (state / token / structured). Neo4j checks
    it again under the review lock; FalkorDB keeps it in the first ``WHERE`` with no lock.
    """
    if dialect.native:
        guard = f"""WHERE n.scope = 'CANDIDATE'
  AND {checks}
  AND {tenant_scope_cypher("n")}"""
        return guard, ""
    guard = f"WHERE {tenant_scope_cypher('n')}"
    lock = f"""{_REVIEW_LOCK}
            AND {checks}
            """
    return guard, lock


_STRUCTURED = "n.candidate_structured IS NOT NULL"


def _claim_ingest_cypher(dialect: CypherDialect) -> str:
    """``pending``/``failed`` -> ``ingesting`` in ONE statement (spec E3c-2 step 1).

    The namespace erasure epoch is stamped here because the next step copies the candidate's quotes
    into a new episode: that copy is refused if an erase touched the namespace after this claim.
    Only ``$keep_episode_uuid`` survives as the current episode, so an unusable one cannot be
    resumed after a crash; ``approval_episode_uuids`` still lists it for a later reject.
    """
    guard, lock = _guarded_match(
        dialect,
        f"{_STRUCTURED} AND coalesce(n.approval_state, 'pending') IN $allowed_from",
    )
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{guard}
{lock}OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
WITH n, coalesce(f.erasure_epoch, 0) AS epoch
SET n.approval_state = 'ingesting',
    n.approval_erasure_epoch = epoch,
    n.approval_episode_uuid = CASE WHEN n.approval_episode_uuid = $keep_episode_uuid
        THEN n.approval_episode_uuid ELSE null END,
    n.approval_token = $token,
    n.approval_tier = $tier,
    n.approval_started_at = $started_at,
    n.approval_error = null,
    n.approval_subject_uuid = null,
    n.approval_attempts = coalesce(n.approval_attempts, 0) + 1
RETURN {_APPROVAL_FIELDS},
    {_NAMESPACE_FIELD}
"""


def _set_episode_cypher(dialect: CypherDialect) -> str:
    """Store the evidence episode uuid on an ``ingesting`` claim with this token."""
    guard, lock = _guarded_match(
        dialect, "n.approval_state = 'ingesting' AND n.approval_token = $token"
    )
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{guard}
{lock}SET n.approval_episode_uuid = $episode_uuid,
    n.approval_episode_uuids = CASE WHEN $episode_uuid IN coalesce(n.approval_episode_uuids, []) THEN coalesce(n.approval_episode_uuids, []) ELSE coalesce(n.approval_episode_uuids, []) + [$episode_uuid] END
RETURN count(n) AS updated
"""


def _bind_cypher(dialect: CypherDialect) -> str:
    """``ingesting`` -> ``binding`` with the resolved subject, in ONE statement (step 4).

    The epoch is read again rather than compared with the ingest claim's: any erase in the
    namespace bumps it, and enrichment can take hours. An erased evidence episode is refused by
    the write's source check, and a namespace erase deletes the candidate itself.
    """
    guard, lock = _guarded_match(
        dialect, "n.approval_state = 'ingesting' AND n.approval_token = $token"
    )
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{guard}
{lock}MATCH (s:Entity {{uuid: $subject_uuid}})
WHERE {_subject_guards()}
OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
WITH n, coalesce(f.erasure_epoch, 0) AS epoch
SET n.approval_state = 'binding',
    n.approval_subject_uuid = $subject_uuid,
    n.approval_erasure_epoch = epoch
RETURN {_APPROVAL_FIELDS},
    {_NAMESPACE_FIELD}
"""


def _begin_reject_cypher(dialect: CypherDialect) -> str:
    """``pending``/``failed``, or a ``rejecting`` claim older than ``$stale_before``, -> ``rejecting``.

    The claimer's own ``$token`` is stored as ``approval_reject_token``; only the delete that
    presents it may remove the candidate (S5).
    """
    guard, lock = _guarded_match(
        dialect,
        f"{_STRUCTURED} AND (coalesce(n.approval_state, 'pending') IN ['pending', 'failed']"
        " OR (n.approval_state = 'rejecting'"
        " AND coalesce(n.approval_reject_started_at, '') < $stale_before))",
    )
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{guard}
{lock}SET n.approval_state = 'rejecting',
    n.approval_reject_token = $token,
    n.approval_reject_started_at = $now,
    n.approval_error = null
RETURN {_APPROVAL_FIELDS},
    {_NAMESPACE_FIELD}
"""


def _abort_reject_cypher(dialect: CypherDialect, *, with_token: bool = False) -> str:
    """``rejecting`` -> ``failed`` with ``$code`` (the erase did not succeed).

    With ``with_token`` only the claim holding ``$token`` may abort.
    """
    checks = f"{_STRUCTURED} AND n.approval_state = 'rejecting'"
    if with_token:
        checks += " AND n.approval_reject_token = $token"
    guard, lock = _guarded_match(dialect, checks)
    return f"""
MATCH (n:Entity {{uuid: $uuid}})
{guard}
{lock}SET n.approval_state = 'failed',
    n.approval_error = $code
RETURN count(n) AS aborted
"""


def _list_stuck_cypher() -> str:
    """Structured candidates in ``ingesting``, or ``binding`` since before ``$binding_older_than``.

    Each listed row is stamped ``approval_checked_at`` and the least recently checked come first,
    so candidates that cannot advance yet never keep the others out of the page.
    """
    return """
MATCH (n:Entity)
WHERE n.scope = 'CANDIDATE'
  AND n.candidate_structured IS NOT NULL
  AND (n.approval_state = 'ingesting'
       OR (n.approval_state = 'binding' AND toString(n.approval_started_at) < $binding_older_than)
       OR (n.approval_state = 'rejecting'
           AND coalesce(n.approval_reject_started_at, '') < $binding_older_than))
WITH n ORDER BY coalesce(n.approval_checked_at, n.approval_started_at) LIMIT $limit
SET n.approval_checked_at = $now
RETURN n.uuid AS uuid,
    coalesce(n.namespace, n.group_id) AS namespace,
    n.approval_state AS approval_state
"""


def _mention_candidates_cypher(dialect: CypherDialect) -> str:
    """Entities MENTIONED by the queue episode or its twin, with the recall visibility filters.

    Mirrors ``_find_entities_by_relation_said_impl``: a native (FalkorDB) query projects the
    retired checks with ``WITH ... AS _x_active`` and filters afterwards, never inlining a
    pattern comprehension in ``WHERE``.
    """
    native = dialect.native
    entity_predicate = (
        f"{non_derived_view_cypher('n')} "
        f"AND {non_structural_memory_cypher('n')} AND {tenant_scope_cypher('n')} "
        f"AND {entity_not_withheld_cypher('n')}"
    )
    retired_e = memory_retired_cypher("e", native=native, mentioning_episodes="[]")
    episode_predicate = (
        f"n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> '' AND {tenant_scope_cypher('e')} "
        f"AND {entity_not_withheld_cypher('e')}"
    )
    source = """
MATCH (q:Episodic {uuid: $episode_uuid})
WITH q.uuid AS q_uuid, q.resolved_episode_uuid AS twin_uuid
MATCH (e:Episodic)-[m:MENTIONS]->(n:Entity)
"""
    episode_match = "e.uuid IN [q_uuid, twin_uuid]"
    gates = row_erasure_gate_cypher("e", "e, m, n") + row_erasure_gate_cypher("n", "m, n")
    returns = f"""{gates}RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels,
    n.entity_kind AS entity_kind, collect(m.surfaces) AS surface_lists
ORDER BY uuid
LIMIT $limit
"""
    if native:
        retired_n = memory_retired_cypher(
            "n", native=True, mentioning_episodes="[(re:Episodic)-[:MENTIONS]->(n) | re]"
        )
        return f"""{source}WHERE {episode_match}
  AND {entity_predicate}
  AND coalesce(n.scope, 'PERSISTENT') <> 'CANDIDATE'
  AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'
  AND {episode_predicate}
WITH e, m, n, NOT {retired_e} AS _e_active, NOT {retired_n} AS _n_active
WHERE _e_active AND _n_active
{returns}"""
    visibility = default_recall_visibility_cypher(
        "n", include_retired=False, native=False
    )
    return f"""{source}WHERE {episode_match}
  AND {entity_predicate}
  AND {visibility}
  AND {episode_predicate} AND NOT {retired_e}
{returns}"""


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
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None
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
    neo4j: _CypherExecutor,
    *,
    uuid: str,
    namespace: str | None,
    subject_uuid: str,
    token: str,
    tier: str,
    started_at: str,
    allowed_from: tuple[str, ...] = ("pending", "failed"),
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
            "allowed_from": list(allowed_from),
            "namespace_key": normalize_namespace(namespace),
            **tenant_scope_params(namespace),
        },
    )
    if not rows:
        return None
    return dict(rows[0])


def fail_candidate_approval(
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None, token: str, code: str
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


def claim_candidate_ingest(
    neo4j: _CypherExecutor,
    *,
    uuid: str,
    namespace: str | None,
    token: str,
    tier: str,
    started_at: str,
    allowed_from: tuple[str, ...] = ("pending", "failed"),
    keep_episode_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Claim a mention-form candidate: ``pending``/``failed`` -> ``ingesting`` (ONE statement).

    ``keep_episode_uuid`` is the stored evidence episode the caller found usable; any other stored
    one is cleared. Returns the approval fields (``approval_episode_uuid`` may be null) and the
    candidate's own ``namespace``, or None when nothing matched (a wrong state, a non-structured
    candidate or a missing one).
    """
    rows = neo4j.execute(
        _claim_ingest_cypher(dialect_for(neo4j)),
        {
            "uuid": uuid,
            "token": token,
            "tier": tier,
            "started_at": started_at,
            "allowed_from": list(allowed_from),
            "keep_episode_uuid": keep_episode_uuid,
            "namespace_key": normalize_namespace(namespace),
            **tenant_scope_params(namespace),
        },
    )
    return dict(rows[0]) if rows else None


def set_candidate_episode(
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None, token: str, episode_uuid: str
) -> bool:
    """Store the evidence episode uuid, only while ``ingesting`` under this token."""
    rows = neo4j.execute(
        _set_episode_cypher(dialect_for(neo4j)),
        {
            "uuid": uuid,
            "token": token,
            "episode_uuid": episode_uuid,
            **tenant_scope_params(namespace),
        },
    )
    return bool(rows and int(rows[0].get("updated", 0)) > 0)


def bind_candidate_subject(
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None, token: str, subject_uuid: str
) -> dict[str, Any] | None:
    """Bind the resolved subject: ``ingesting`` -> ``binding`` under this token (ONE statement).

    The subject guards are the E3c-1 claim's; the fence epoch is read in the same statement.
    Returns the approval fields, or None when the state/token moved or the subject is not an
    ordinary memory entity in the candidate's namespace.
    """
    rows = neo4j.execute(
        _bind_cypher(dialect_for(neo4j)),
        {
            "uuid": uuid,
            "token": token,
            "subject_uuid": subject_uuid,
            "namespace_key": normalize_namespace(namespace),
            **tenant_scope_params(namespace),
        },
    )
    return dict(rows[0]) if rows else None


def begin_candidate_reject(
    neo4j: _CypherExecutor,
    *,
    uuid: str,
    namespace: str | None,
    token: str | None = None,
    stale_after_s: float = 300.0,
) -> dict[str, Any] | None:
    """CAS ``pending``/``failed``/stale ``rejecting`` -> ``rejecting`` under a fresh claim token.

    Returns the approval fields (including ``approval_episode_uuid(s)`` and the stored
    ``approval_reject_token``), or None when the candidate is not claimable.
    """
    now = datetime.now(UTC)
    rows = neo4j.execute(
        _begin_reject_cypher(dialect_for(neo4j)),
        {
            "uuid": uuid,
            "token": token or str(uuidlib.uuid4()),
            "now": now.isoformat(),
            "stale_before": (now - timedelta(seconds=stale_after_s)).isoformat(),
            **tenant_scope_params(namespace),
        },
    )
    return dict(rows[0]) if rows else None


def abort_candidate_reject(
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None, code: str, token: str | None = None
) -> bool:
    """CAS ``rejecting`` -> ``failed`` with ``approval_error = code``. True when one moved.

    When ``token`` is given only the claim that holds it may abort.
    """
    params: dict[str, Any] = {"uuid": uuid, "code": code, **tenant_scope_params(namespace)}
    if token is not None:
        params["token"] = token
    rows = neo4j.execute(
        _abort_reject_cypher(dialect_for(neo4j), with_token=token is not None), params
    )
    return bool(rows and int(rows[0].get("aborted", 0)) > 0)


def list_stuck_candidate_approvals(
    neo4j: _CypherExecutor, *, binding_older_than: str, limit: int
) -> list[dict[str, Any]]:
    """Structured candidates the scheduler should advance, across namespaces, least recently
    checked first.

    ``ingesting`` candidates, plus ``binding`` ones whose ``approval_started_at`` is before
    ``binding_older_than`` (an ISO instant). No tenant filter; bounded to 1..100 rows.
    """
    rows = neo4j.execute(
        _list_stuck_cypher(),
        {
            "binding_older_than": binding_older_than,
            "limit": max(1, min(int(limit), 100)),
            "now": datetime.now(UTC).isoformat(),
        },
    )
    return [dict(row) for row in rows]


def fetch_mention_candidates(
    neo4j: _CypherExecutor, *, episode_uuid: str, namespace: str | None
) -> list[dict[str, Any]]:
    """Entities the queue episode or its twin mention, for subject resolution.

    Each row: ``uuid, name, labels, entity_kind, surfaces`` (the MENTIONS ``surfaces`` JSON
    strings, merged across the two episodes). Candidates, ``GONE``, retired, derived-view and
    structural entities are excluded, as in ``find_entities_by_relation_said``.
    """
    rows = neo4j.execute(
        _mention_candidates_cypher(dialect_for(neo4j)),
        {
            "episode_uuid": episode_uuid,
            "limit": _MENTION_LIMIT,
            **tenant_scope_params(namespace),
        },
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        surfaces: list[str] = []
        for group in row.get("surface_lists") or []:
            for item in group or []:
                if item not in surfaces:
                    surfaces.append(item)
        out.append(
            {
                "uuid": row.get("uuid"),
                "name": row.get("name"),
                "labels": list(row.get("labels") or []),
                "entity_kind": row.get("entity_kind"),
                "surfaces": surfaces,
            }
        )
    return out


def pending_candidate_assertion_ids(
    neo4j: _CypherExecutor, *, uuid: str, namespace: str | None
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


def _unembedded_assertions_cypher(dialect: CypherDialect, *, scoped: bool) -> str:
    """Candidates' approval-founded assertions still missing a name embedding.

    Random order: one permanently unembeddable row must not starve the rest of the queue.
    """
    session = "t.session_id = $session_id" if scoped else (
        "t.session_id STARTS WITH 'candidate:'"
    )
    return f"""
MATCH (t:TurnEvidence)-[:FOUNDS]->(a:TypedAssertion)
WHERE {session}
  AND t.origin = 'candidate_approval'
  AND a.name_embedding IS NULL
  AND trim(coalesce(a.stated_span, '')) <> ''
  AND NOT coalesce(a.superseded, false)
  AND {scalar_assertion_visible("a")}
{scalar_assertion_erasure_gate("a", "a")}
{scalar_source_lookup(dialect)}
WITH a, turn, episode WHERE {SCALAR_SOURCE_VERIFIED_OR_ABSENT}
WITH DISTINCT a.assertion_id AS assertion_id, a.stated_span AS stated_span
WITH assertion_id, stated_span, rand() AS _shuffle
ORDER BY _shuffle
LIMIT $limit
RETURN assertion_id, stated_span
"""


def unembedded_candidate_assertions(
    neo4j: _CypherExecutor, *, uuid: str | None, limit: int
) -> list[dict[str, Any]]:
    """Approval-founded scalar assertions with no ``name_embedding``, random order, bounded.

    ``uuid`` scopes to that candidate's ``TurnEvidence`` (``session_id = 'candidate:<uuid>'``);
    ``None`` reads every candidate's. Withheld, erased and being-erased rows are dropped by the
    same read guard ``assertions_for_entity(read_guarded=True)`` uses.
    """
    params: dict[str, Any] = {
        "limit": max(1, min(int(limit), 100)),
        **same_memory_scope_params(),
    }
    if uuid is not None:
        params["session_id"] = f"candidate:{uuid}"
    rows = neo4j.execute(
        _unembedded_assertions_cypher(dialect_for(neo4j), scoped=uuid is not None),
        params,
    )
    return [dict(row) for row in rows]


def store_candidate_assertion_vectors(
    neo4j: _CypherExecutor, *, rows: list[dict[str, Any]], embed_version: str
) -> int:
    """Set a missing ``name_embedding`` on rows that still match their read snapshot."""
    if not rows:
        return 0
    vector = dialect_for(neo4j).vector("row.vector")
    result = neo4j.execute(
        f"""
UNWIND $rows AS row
MATCH (a:TypedAssertion {{assertion_id: row.assertion_id}})
WHERE a.stated_span = row.stated_span
  AND a.name_embedding IS NULL
  AND NOT coalesce(a.superseded, false)
SET a.name_embedding = {vector},
    a.embed_version = $embed_version
RETURN count(a) AS stored
""",
        {"rows": rows, "embed_version": embed_version},
    )
    return int(result[0].get("stored", 0) or 0) if result else 0
