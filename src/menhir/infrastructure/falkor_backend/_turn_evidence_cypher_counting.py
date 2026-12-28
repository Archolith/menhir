"""Counting claim/cursor/occurrence cypher builders.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4
from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER
from menhir.domain.namespace import (
    graphiti_search_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.claim_reread_block import (
    claim_reread_blocked_turn_filter,
    claim_reread_blocked_turns_block,
)
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_core import (
    _parse_iso, _norm_instant, advance_keys_cypher_falkor,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import (
    counting_cursor_keys_falkor, counting_key_storable, counting_key_storable_cypher,
    counting_namespace_key, sanitize_silo_params_falkor,
)

class _RepositoryExecutor(Protocol):
    """The read surface the overlapping-occurrence queries need from a repository."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]: ...


def claim_counting_namespace_falkor(
    repo: Any, *, namespace: str, run_id: str, lease_seconds: int, now: str
) -> dict[str, Any] | None:
    if not counting_key_storable(namespace):
        return None
    dt_now = _parse_iso(now) or datetime.now(UTC)
    now_iso = encode_instant(dt_now)
    lease_expires = encode_instant(dt_now + timedelta(seconds=int(lease_seconds)))
    rows = repo.execute(
        """
        MERGE (w:CountingConsolidationWatermark {group_id: $ns})
        ON CREATE SET w.incarnation = $new_inc, w.epoch = 0, w.created_at = $now
        SET w.last_claim_attempt_at = $now
        WITH w
        WHERE w.owner IS NULL OR w.lease_expires_at IS NULL
              OR toString(w.lease_expires_at) < $now OR w.owner = $run_id
        SET w.incarnation = coalesce(w.incarnation, $new_inc), w.owner = $run_id,
            w.epoch = coalesce(w.epoch, 0) + 1,
            w.lease_expires_at = $lease_expires
        RETURN w.incarnation AS incarnation, w.epoch AS epoch,
               coalesce(w.rebuild_subjects, []) AS rebuild_subjects
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "run_id": str(run_id),
            "new_inc": uuid4().hex,
            "now": now_iso,
            "lease_expires": lease_expires,
        },
    )
    if not rows:
        return None
    return {
        "incarnation": str(rows[0]["incarnation"]),
        "epoch": int(rows[0]["epoch"]),
        "rebuild_subjects": [str(s) for s in (rows[0].get("rebuild_subjects") or []) if s],
    }


def renew_counting_claim_falkor(
    repo: Any,
    *,
    namespace: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    lease_seconds: int,
    now: str,
) -> bool:
    dt_now = _parse_iso(now) or datetime.now(UTC)
    lease_expires = encode_instant(dt_now + timedelta(seconds=int(lease_seconds)))
    rows = repo.execute(
        """
        MATCH (w:CountingConsolidationWatermark {group_id: $ns})
        WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
        SET w.lease_expires_at = $lease_expires
        RETURN count(w) AS c
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            "lease_expires": lease_expires,
        },
    )
    return bool(rows) and int(rows[0]["c"]) > 0


def release_counting_claim_falkor(
    repo: Any,
    *,
    namespace: str,
    run_id: str,
    incarnation: str,
    rebuilt_subjects: list[str] | None = None,
) -> None:
    repo.execute(
        """
        MATCH (w:CountingConsolidationWatermark {group_id: $ns})
        WHERE w.owner = $run_id AND w.incarnation = $inc
        SET w.owner = null, w.lease_expires_at = null,
            w.rebuild_subjects = [s IN coalesce(w.rebuild_subjects, []) WHERE NOT (s IN $done)]
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "run_id": str(run_id),
            "inc": str(incarnation),
            "done": [str(s) for s in (rebuilt_subjects or []) if s],
        },
    )


def advance_counting_cursor_falkor(
    repo: Any,
    *,
    namespace: str,
    cursor_at: str,
    cursor_uuid: str,
    perceiver_version: str,
    at: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    silo_params: dict[str, Any],
) -> list[dict[str, Any]]:
    clean_silo = sanitize_silo_params_falkor(silo_params)
    clean_silo.pop("null_key", None)
    clean_silo["keys"] = counting_cursor_keys_falkor(clean_silo["keys"])
    return repo.execute(
        """
        MATCH (f:CountingConsolidationWatermark {group_id: $ns})
        WHERE f.owner = $run_id AND f.incarnation = $inc AND f.epoch = $epoch
        UNWIND $keys AS k
        MERGE (w:CountingConsolidationWatermark {group_id: k})
        """
        + advance_keys_cypher_falkor("f")
        + """
        RETURN count(DISTINCT f) AS c
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "cursor_at": _norm_instant(cursor_at) or cursor_at,
            "cu": cursor_uuid,
            "pv": str(perceiver_version),
            "at": _norm_instant(at) or at,
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            **clean_silo,
        },
    )


def current_version_occurrence_spans_falkor(
    repo: Any,
    *,
    namespace: str,
    turn_ids: list[str],
    perceiver_version: str,
    include_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    rows = repo.execute(
        f"""
        MATCH (a:TypedAssertion)
        WHERE {tenant_scope_cypher("a")}
              AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(a.claim_ordinal, 0) = 1
              AND a.episode_uuid IN $turn_ids AND a.perceiver_version = $pv
              AND NOT coalesce(a.binding_pending, false)
        OPTIONAL MATCH (h:TypedAssertionHead)-[:CURRENT]->(a)
        WITH a, count(h) AS curr_cnt
        WHERE curr_cnt > 0 OR a.assertion_id IN $include
        RETURN a.assertion_id AS assertion_id, a.episode_uuid AS episode_uuid,
               a.span_start AS span_start, a.span_end AS span_end
        ORDER BY a.episode_uuid, a.span_start, a.assertion_id
        """,
        params={
            "turn_ids": turn_ids,
            "pv": str(perceiver_version),
            "include": [str(i) for i in (include_ids or []) if i],
            **tenant_scope_params(namespace),
        },
    )
    return [dict(r) for r in rows]


def retire_prior_version_occurrences_falkor(
    repo: Any,
    *,
    namespace: str,
    turn_ids: list[str],
    perceiver_version: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    keep_ids: list[str] | None = None,
    promote_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    now = falkor_now()
    return repo.execute(
        f"""
        OPTIONAL MATCH (w:CountingConsolidationWatermark {{group_id: $ns}})
        WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
        SET w.last_retire_at = $now
        WITH w, w IS NOT NULL AS fence_ok
        {claim_reread_blocked_turns_block("w, fence_ok")}
        OPTIONAL MATCH (h:TypedAssertionHead)-[cr:CURRENT]->(a:TypedAssertion)
        WHERE fence_ok AND {tenant_scope_cypher("a")}
              AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(a.claim_ordinal, 0) = 1
              AND a.episode_uuid IN $turn_ids
              AND coalesce(a.perceiver_version, '') <> $pv
              AND {claim_reread_blocked_turn_filter('a')}
              AND NOT (a.assertion_id IN $keep)
        SET a.superseded = true, a.expired_at = $now,
            a.retired_reason = 'counting_reversion'
        DELETE cr
        WITH w, fence_ok, h, a
        OPTIONAL MATCH (h)-[:HAS_VERSION]->(n:TypedAssertion)
        WHERE a IS NOT NULL AND n.assertion_id IN $promote AND n.perceiver_version = $pv
              AND NOT coalesce(n.binding_pending, false)
        WITH w, fence_ok, h, a, n ORDER BY n.recorded_at ASC, n.assertion_id ASC
        WITH w, fence_ok, h, a, collect(n)[0] AS n
        FOREACH (_ IN CASE WHEN n IS NULL THEN [] ELSE [1] END |
            SET n.superseded = false, a.superseded_by = n.assertion_id
            MERGE (h)-[:CURRENT]->(n)
            MERGE (n)-[:SUPERSEDES]->(a))
        WITH w, fence_ok, collect(DISTINCT a.subject_uuid) AS subjects
        FOREACH (_ IN CASE WHEN fence_ok AND size(subjects) > 0 THEN [1] ELSE [] END |
            SET w.rebuild_subjects = reduce(
                acc = [], s IN coalesce(w.rebuild_subjects, []) + subjects |
                CASE WHEN s IN acc THEN acc ELSE acc + s END))
        RETURN fence_ok, subjects
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            "turn_ids": turn_ids,
            "pv": str(perceiver_version),
            "keep": [str(k) for k in (keep_ids or []) if k],
            "promote": [str(p) for p in (promote_ids or []) if p],
            "now": now,
            **tenant_scope_params(namespace),
        },
    )


def overlapping_version_occurrences_falkor(
    repo: _RepositoryExecutor, *, namespaces: list[str] | None
) -> list[dict[str, Any]]:
    # An erase marks a turn while this reads; only turns already blocked are listed, and retirement
    # re-checks the mark in its own statement. Live rows are grouped per episode first, so the
    # blocked-turn lookup is one indexed MATCH per overlapping episode rather than one per row.
    rows = repo.execute(
        f"""
        MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
        WHERE a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(a.claim_ordinal, 0) = 1
              AND NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
              AND {tenant_scope_cypher("a")}
        WITH a.episode_uuid AS episode,
             count(DISTINCT coalesce(a.perceiver_version, '')) AS versions,
             collect(DISTINCT a) AS rows
        WHERE versions > 1 AND episode IS NOT NULL
        MATCH (t:TurnEvidence {{turn_id: episode}})
        WHERE t.claim_reread_blocked = true
        UNWIND rows AS a
        RETURN a.namespace AS namespace, a.assertion_id AS assertion_id,
               a.subject_uuid AS subject_uuid, a.episode_uuid AS episode_uuid,
               a.perceiver_version AS perceiver_version,
               a.count_status AS count_status,
               a.span_start AS span_start, a.span_end AS span_end
        ORDER BY a.namespace, a.episode_uuid, coalesce(a.expired_at, a.recorded_at) ASC,
                 a.assertion_id ASC
        """,
        params=graphiti_search_scope_params(namespaces),
    )
    return [dict(r) for r in rows]


def retire_overlapping_version_occurrences_falkor(
    repo: _RepositoryExecutor,
    *,
    namespace: str,
    pairs: list[tuple[str, str]],
    run_id: str,
    incarnation: str,
    epoch: int,
) -> list[dict[str, Any]]:
    if not pairs:
        return []
    now = falkor_now()
    # An indexed lookup on a property of `la` fails when `la` is absent, so the episode is carried
    # as a value and the two rows are compared after both reads.
    return repo.execute(
        f"""
        OPTIONAL MATCH (w:CountingConsolidationWatermark {{group_id: $ns}})
        WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
        SET w.last_retire_at = $now
        WITH w, w IS NOT NULL AS fence_ok
        UNWIND $pairs AS pair
        WITH w, fence_ok, pair[0] AS loser_id, pair[1] AS winner_id
        OPTIONAL MATCH (lh:TypedAssertionHead)-[lr:CURRENT]->(la:TypedAssertion)
        WHERE fence_ok
              AND la.assertion_id = loser_id
              AND NOT coalesce(la.superseded, false)
              AND NOT coalesce(la.binding_pending, false)
              AND la.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(la.claim_ordinal, 0) = 1
              AND {tenant_scope_cypher("la")}
        WITH w, fence_ok, winner_id, la, lr, coalesce(la.episode_uuid, '') AS episode
        OPTIONAL MATCH (wh:TypedAssertionHead)-[:CURRENT]->(wa:TypedAssertion)
        WHERE wa.assertion_id = winner_id
              AND NOT coalesce(wa.superseded, false)
              AND NOT coalesce(wa.binding_pending, false)
              AND wa.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(wa.claim_ordinal, 0) = 1
              AND {tenant_scope_cypher("wa")}
        OPTIONAL MATCH (t:TurnEvidence)
        WHERE t.turn_id = episode AND t.claim_reread_blocked = true
        WITH w, fence_ok, la, lr, wa,
             (la IS NOT NULL AND wa IS NOT NULL AND t IS NOT NULL
              AND wa.episode_uuid = episode
              AND coalesce(wa.perceiver_version, '') <> coalesce(la.perceiver_version, '')
             ) AS retire_ok
        FOREACH (_ IN CASE WHEN retire_ok THEN [1] ELSE [] END |
            SET la.superseded = true, la.expired_at = $now,
                la.retired_reason = 'counting_reversion',
                la.superseded_by = wa.assertion_id)
        WITH w, fence_ok,
             CASE WHEN retire_ok THEN la.subject_uuid ELSE null END AS retired_subject,
             CASE WHEN retire_ok THEN lr ELSE null END AS retired_edge
        WITH w, fence_ok,
             collect(DISTINCT retired_subject) AS subject_rows,
             collect(DISTINCT retired_edge) AS edge_rows
        WITH w, fence_ok,
             [s IN subject_rows WHERE s IS NOT NULL] AS subjects,
             [e IN edge_rows WHERE e IS NOT NULL] AS retired_edges
        FOREACH (e IN retired_edges | DELETE e)
        FOREACH (_ IN CASE WHEN fence_ok AND size(subjects) > 0 THEN [1] ELSE [] END |
            SET w.rebuild_subjects = reduce(
                acc = [], s IN (coalesce(w.rebuild_subjects, []) + subjects) |
                CASE WHEN s IN acc THEN acc ELSE acc + s END))
        RETURN fence_ok, subjects
        """,
        params={
            "ns": counting_namespace_key(namespace),
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            "pairs": [[str(loser), str(winner)] for loser, winner in pairs],
            "now": now,
            **tenant_scope_params(namespace),
        },
    )


def mark_counting_flag_state_falkor(
    repo: Any,
    *,
    namespace: str,
    enabled: bool,
    at: str,
    create_only: bool = False,
    match: bool = False,
) -> None:
    if not counting_key_storable(namespace):
        return
    if create_only:
        query = """
        MERGE (m:CountingFlagState {namespace_key: $ns})
        ON CREATE SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
                      m.updated_at = $at
        """
    else:
        query = """
        MERGE (m:CountingFlagState {namespace_key: $ns})
        SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
            m.updated_at = $at
        """
    repo.execute(
        query,
        params={
            "ns": counting_namespace_key(namespace),
            "enabled": bool(enabled),
            "match": bool(match),
            "at": _norm_instant(at) or at,
        },
    )


def counting_flag_sweep_targets_falkor(
    repo: Any,
    *,
    enabled: bool,
    namespaces: list[str] | None,
    limit: int,
    match: bool = False,
) -> list[str]:
    ns_param = None if namespaces is None else [counting_namespace_key(str(n)) for n in namespaces]
    repo.execute(
        f"""
        MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
        WHERE a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
          AND coalesce(a.claim_ordinal, 0) = 1
        WITH DISTINCT a.namespace AS ns
        WHERE ns IS NOT NULL AND ns <> '' AND {counting_key_storable_cypher("ns")}
          AND ($namespaces IS NULL OR ns IN $namespaces)
        OPTIONAL MATCH (existing:CountingFlagState {{namespace_key: ns}})
        WITH ns, count(existing) AS existing_cnt
        WHERE existing_cnt = 0
        MERGE (m:CountingFlagState {{namespace_key: ns}})
        ON CREATE SET m.group_id = ns, m.enabled = true, m.updated_at = $now
        """,
        params={"namespaces": ns_param, "now": falkor_now()},
    )
    rows = repo.execute(
        """
        MATCH (m:CountingFlagState)
        WHERE (m.enabled <> $enabled OR coalesce(m.match, false) <> $match)
              AND ($namespaces IS NULL OR m.namespace_key IN $namespaces)
        RETURN m.namespace_key AS namespace
        ORDER BY m.namespace_key
        LIMIT $limit
        """,
        params={
            "enabled": bool(enabled),
            "match": bool(match),
            "namespaces": ns_param,
            "limit": int(limit),
        },
    )
    return [str(r["namespace"]) for r in rows]
