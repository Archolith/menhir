"""Version occurrences, flag sweeps, and scalar claims.

Part of TurnEvidenceRepository; composed by menhir.infrastructure.turn_evidence_repository.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.assertion_operations import (
    COUNTING_OCCURRENCE_OPS_CYPHER, VALUE_CLAIM_OPS_CYPHER,
)
from menhir.domain.namespace import (
    graphiti_search_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.claim_reread_block import (
    claim_reread_blocked_turn_filter,
    claim_reread_blocked_turns_block,
)
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.turn_evidence_repository_core import CountingFenceLost

class TurnEvidenceOccurrencesMixin:
    """Version occurrences, flag sweeps, and scalar claims."""

    def prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
    ) -> list[dict[str, Any]]:
        """Current occurrence claims on these turns stamped by another counting version (the rows
        a re-read may replace), with their spans. Read-only."""
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        rows = self._neo4j.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE """ + tenant_scope_cypher("a") + """
                  AND a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(a.claim_ordinal, 0) = 1
                  AND a.episode_uuid IN $turn_ids
                  AND coalesce(a.perceiver_version, '') <> $pv
            RETURN a.assertion_id AS assertion_id, h.source_key AS source_key,
                   a.episode_uuid AS episode_uuid, a.span_start AS span_start,
                   a.span_end AS span_end, a.subject_uuid AS subject_uuid
            ORDER BY a.episode_uuid, a.span_start, a.assertion_id
            """,
            params={"turn_ids": ids, "pv": str(perceiver_version),
                    **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def current_version_occurrence_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Spans of the bound occurrences of this counting version stored on these turns: the
        current ones (by any run, including a partial earlier one) and `include_ids` (this run's
        rows waiting for their head). What a re-read actually stored, for rule B. Read-only."""
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        rows = self._neo4j.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE """ + tenant_scope_cypher("a") + """
                  AND a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(a.claim_ordinal, 0) = 1
                  AND a.episode_uuid IN $turn_ids AND a.perceiver_version = $pv
                  AND NOT coalesce(a.binding_pending, false)
                  AND (EXISTS { MATCH (:TypedAssertionHead)-[:CURRENT]->(a) }
                       OR a.assertion_id IN $include)
            RETURN a.assertion_id AS assertion_id, a.episode_uuid AS episode_uuid,
                   a.span_start AS span_start, a.span_end AS span_end
            ORDER BY a.episode_uuid, a.span_start, a.assertion_id
            """,
            params={"turn_ids": ids, "pv": str(perceiver_version),
                    "include": [str(i) for i in (include_ids or []) if i],
                    **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def retire_prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        run_id: str, incarnation: str, epoch: int,
        keep_ids: list[str] | None = None, promote_ids: list[str] | None = None,
    ) -> list[str]:
        """Retire current occurrence claims on these turns stamped by another counting version,
        in one fenced query. `keep_ids` are left current. A retired row's head passes CURRENT to
        its new-version row among `promote_ids` in the same statement: the record stores a rank-0
        re-version non-current next to the old row, so the head is never left without its count.
        The retired subjects are added to the watermark's rebuild list in the same statement (the
        owner clears them on release once rebuilt). Returns those subject_uuids."""
        ids = [str(i) for i in (turn_ids or []) if i]
        rows = self._neo4j.execute(
            """
            OPTIONAL MATCH (w:CountingConsolidationWatermark {group_id: $ns})
            // Lock, then check: an erase or a new owner may commit while this waits.
            SET w.fence_lock = true
            REMOVE w.fence_lock
            WITH w, coalesce(w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch,
                             false) AS fence_ok
            FOREACH (_ IN CASE WHEN fence_ok THEN [1] ELSE [] END |
                SET w.last_retire_at = datetime())
            WITH w, fence_ok
            """ + claim_reread_blocked_turns_block("w, fence_ok") + """
            OPTIONAL MATCH (h:TypedAssertionHead)-[cr:CURRENT]->(a:TypedAssertion)
            WHERE fence_ok AND """ + tenant_scope_cypher("a") + """
                  AND a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(a.claim_ordinal, 0) = 1
                  AND a.episode_uuid IN $turn_ids
                  AND coalesce(a.perceiver_version, '') <> $pv
                  AND """ + claim_reread_blocked_turn_filter("a") + """
                  AND NOT a.assertion_id IN $keep
            SET a.superseded = true, a.expired_at = datetime(),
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
            params={"ns": namespace, "run_id": str(run_id), "inc": str(incarnation),
                    "epoch": int(epoch), "turn_ids": ids, "pv": str(perceiver_version),
                    "keep": [str(k) for k in (keep_ids or []) if k],
                    "promote": [str(p) for p in (promote_ids or []) if p],
                    **tenant_scope_params(namespace)},
        )
        if not rows or not rows[0]["fence_ok"]:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during "
                "retire_prior_version_occurrences")
        return [str(s) for s in (rows[0]["subjects"] or []) if s]

    def overlapping_version_occurrences(
        self, namespaces: list[str] | None,
    ) -> list[dict[str, Any]]:
        """Live counting rows on re-read-blocked turns holding more than one distinct perceiver
        version for the same episode (an old- and new-version row left live by a counting-version
        change). Read-only; an erase can mark the turn or retire a row while this reads, so the
        caller re-checks before retiring."""
        rows = self._neo4j.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(a.claim_ordinal, 0) = 1
                  AND NOT coalesce(a.superseded, false)
                  AND NOT coalesce(a.binding_pending, false)
                  AND """ + tenant_scope_cypher("a") + """
            WITH a.episode_uuid AS episode,
                 count(DISTINCT coalesce(a.perceiver_version, '')) AS versions,
                 collect(DISTINCT a) AS rows
            WHERE versions > 1 AND episode IS NOT NULL
            // An erase marks a turn while this reads; only turns already blocked are listed, and
            // retirement re-checks the mark in its own statement.
            MATCH (t:TurnEvidence {turn_id: episode})
            WHERE t.claim_reread_blocked = true
            UNWIND rows AS a
            RETURN a.namespace AS namespace, a.assertion_id AS assertion_id,
                   a.subject_uuid AS subject_uuid, a.episode_uuid AS episode_uuid,
                   a.perceiver_version AS perceiver_version,
                   a.count_status AS count_status,
                   a.span_start AS span_start, a.span_end AS span_end
            ORDER BY namespace, episode_uuid, coalesce(a.expired_at, a.recorded_at) ASC,
                     a.assertion_id ASC
            """,
            params=graphiti_search_scope_params(namespaces),
        )
        return [dict(r) for r in rows]

    def retire_overlapping_version_occurrences(
        self, namespace: str, pairs: list[tuple[str, str]], *,
        run_id: str, incarnation: str, epoch: int,
    ) -> list[str]:
        """Retire overlapping counting-version losers in one fenced query. Each pair's loser and
        winner are re-checked per pair in the statement: both must still be live counting rows on
        the same re-read-blocked episode in this namespace, stamped by different versions (an erase
        or a counting run can retire a row or mark the turn between the read and this write). The
        loser's CURRENT edge is deleted and its subject added to the watermark's rebuild list; no
        row is promoted and no perceiver_version is written. Returns those subject_uuids."""
        if not pairs:
            return []
        dialect = dialect_for(self._neo4j)
        now = dialect.now("retired_now")
        rows = self._neo4j.execute(
            f"""
            OPTIONAL MATCH (w:CountingConsolidationWatermark {{group_id: $ns}})
            WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
            SET w.last_retire_at = {now}
            WITH w, w IS NOT NULL AS fence_ok
            UNWIND $pairs AS pair
            WITH w, fence_ok, pair[0] AS loser_id, pair[1] AS winner_id
            // An erase or another counting run can retire a row, move a CURRENT head or mark the
            // turn after the read; this per-pair re-check closes that race.
            OPTIONAL MATCH (lh:TypedAssertionHead)-[lr:CURRENT]->(la:TypedAssertion)
            WHERE fence_ok
                  AND la.assertion_id = loser_id
                  AND NOT coalesce(la.superseded, false)
                  AND NOT coalesce(la.binding_pending, false)
                  AND la.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(la.claim_ordinal, 0) = 1
                  AND """ + tenant_scope_cypher("la") + """
            OPTIONAL MATCH (wh:TypedAssertionHead)-[:CURRENT]->(wa:TypedAssertion)
            WHERE la IS NOT NULL
                  AND wa.assertion_id = winner_id
                  AND NOT coalesce(wa.superseded, false)
                  AND NOT coalesce(wa.binding_pending, false)
                  AND wa.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                  AND coalesce(wa.claim_ordinal, 0) = 1
                  AND """ + tenant_scope_cypher("wa") + f"""
                  AND wa.episode_uuid = la.episode_uuid
                  AND coalesce(wa.perceiver_version, '')
                      <> coalesce(la.perceiver_version, '')
            OPTIONAL MATCH (t:TurnEvidence {{turn_id: la.episode_uuid}})
            WHERE t.claim_reread_blocked = true
            WITH w, fence_ok, la, lr, wa,
                 (la IS NOT NULL AND wa IS NOT NULL AND t IS NOT NULL) AS retire_ok
            WITH w, fence_ok, la, lr, wa, retire_ok,
                 CASE WHEN retire_ok THEN la.subject_uuid ELSE null END AS retired_subject,
                 CASE WHEN retire_ok THEN lr ELSE null END AS retired_edge
            FOREACH (_ IN CASE WHEN retire_ok THEN [1] ELSE [] END |
                SET la.superseded = true, la.expired_at = {now},
                    la.retired_reason = 'counting_reversion',
                    la.superseded_by = wa.assertion_id)
            DELETE retired_edge
            WITH w, fence_ok, collect(DISTINCT retired_subject) AS subjects
            FOREACH (_ IN CASE WHEN fence_ok AND size(subjects) > 0 THEN [1] ELSE [] END |
                SET w.rebuild_subjects = reduce(
                    acc = [], s IN coalesce(w.rebuild_subjects, []) + subjects |
                    CASE WHEN s IN acc THEN acc ELSE acc + s END))
            RETURN fence_ok, subjects
            """,
            params={"ns": namespace, "run_id": str(run_id), "inc": str(incarnation),
                    "epoch": int(epoch),
                    "pairs": [[str(loser), str(winner)] for loser, winner in pairs],
                    **dialect.now_params("retired_now"),
                    **tenant_scope_params(namespace)},
        )
        if not rows or not rows[0]["fence_ok"]:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during "
                "retire_overlapping_version_occurrences")
        return [str(s) for s in (rows[0]["subjects"] or []) if s]

    def mark_counting_flag_state(
        self, namespace: str, *, enabled: bool, at: str, create_only: bool = False,
        match: bool = False,
    ) -> None:
        """Record the counting flag value (and the 4R match fold mode) last applied to this
        namespace, for the flag sweep. create_only: set it only if no marker exists; only a
        completed sweep may flip one. A marker with no `match` reads as match off."""
        if create_only:
            query = """
            MERGE (m:CountingFlagState {namespace_key: $ns})
            ON CREATE SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
                          m.updated_at = datetime($at)
            """
        else:
            query = """
            MERGE (m:CountingFlagState {namespace_key: $ns})
            SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
                m.updated_at = datetime($at)
            """
        self._neo4j.execute(
            query,
            params={"ns": namespace, "enabled": bool(enabled), "match": bool(match), "at": at},
        )

    def counting_flag_sweep_targets(
        self, *, enabled: bool, namespaces: list[str] | None, limit: int, match: bool = False,
    ) -> list[str]:
        """Namespaces whose recorded flag state differs from `enabled` or whose match fold mode
        differs from `match` (need a rebuild sweep).
        First records a create-only enabled=true marker for any namespace that holds current
        occurrence assertions but no marker (counted before markers existed), so the off-sweep
        can find it. Uses the TypedAssertion(operation) index."""
        params = {"namespaces": None if namespaces is None else [str(n) for n in namespaces]}
        self._neo4j.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
              AND coalesce(a.claim_ordinal, 0) = 1
            WITH DISTINCT a.namespace AS ns
            WHERE ns IS NOT NULL AND ns <> ''
              AND ($namespaces IS NULL OR ns IN $namespaces)
              AND NOT EXISTS { MATCH (:CountingFlagState {namespace_key: ns}) }
            MERGE (m:CountingFlagState {namespace_key: ns})
            ON CREATE SET m.group_id = ns, m.enabled = true, m.updated_at = datetime()
            """,
            params=params,
        )
        rows = self._neo4j.execute(
            """
            MATCH (m:CountingFlagState)
            WHERE (m.enabled <> $enabled OR coalesce(m.match, false) <> $match)
                  AND ($namespaces IS NULL OR m.namespace_key IN $namespaces)
            RETURN m.namespace_key AS namespace
            ORDER BY m.namespace_key
            LIMIT $limit
            """,
            params={"enabled": bool(enabled), "match": bool(match),
                    "namespaces": None if namespaces is None else [str(n) for n in namespaces],
                    "limit": int(limit)},
        )
        return [str(r["namespace"]) for r in rows]

    def counting_sweep_subjects(
        self, namespace: str, *, limit: int, after: str = "",
    ) -> list[str]:
        """Subjects with current counted occurrences or a current counted scalar_state View,
        ordered, strictly after `after` (keyset paging)."""
        rows = self._neo4j.execute(
            """
            CALL {
                MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
                WHERE """ + tenant_scope_cypher("a") + """
                      AND a.operation IN """ + COUNTING_OCCURRENCE_OPS_CYPHER + """
                      AND coalesce(a.claim_ordinal, 0) = 1
                      AND a.subject_uuid IS NOT NULL
                RETURN DISTINCT a.subject_uuid AS subject_uuid
                UNION
                MATCH (n:Entity {view_kind: 'scalar_state', group_id: $ns})
                WHERE coalesce(n.view_current, true) AND n.scalar_basis = 'counted'
                      AND n.view_subject_uuid IS NOT NULL
                RETURN DISTINCT n.view_subject_uuid AS subject_uuid
            }
            WITH DISTINCT subject_uuid
            WHERE subject_uuid > $after
            RETURN subject_uuid
            ORDER BY subject_uuid
            LIMIT $limit
            """,
            params={"ns": namespace, "limit": int(limit), "after": str(after or ""),
                    **tenant_scope_params(namespace)},
        )
        return [str(r["subject_uuid"]) for r in rows]

    def scalar_claims_for_turns(
        self, namespace: str, turn_ids: list[str], *, limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Current scalar-lane claims (claim_ordinal 0, operation absolute|delta|expire) already
        stored for these turns, so the counting lane can be told what scalars captured. Bounded."""
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        rows = self._neo4j.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE a.episode_uuid IN $ids AND """ + tenant_scope_cypher("a") + """
                  AND coalesce(a.claim_ordinal, 0) = 0
                  AND a.operation IN """ + VALUE_CLAIM_OPS_CYPHER + """
            RETURN a.episode_uuid AS episode_uuid, a.subject_display AS subject,
                   a.attribute AS attribute, a.scope AS scope, a.unit AS unit,
                   a.operation AS operation, a.value_json AS value_json,
                   a.stated_span AS stated_span
            ORDER BY a.episode_uuid, a.span_start, a.attribute
            LIMIT $limit
            """,
            params={"ids": ids, "limit": int(limit), **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]
