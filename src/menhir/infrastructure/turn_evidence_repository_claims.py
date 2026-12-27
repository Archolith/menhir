"""Scalar/counting dirty scans and counting claims.

Part of TurnEvidenceRepository; composed by menhir.infrastructure.turn_evidence_repository.
"""

from __future__ import annotations

from typing import Any
from menhir.infrastructure.turn_evidence_repository_core import (
    _silo_params, advance_keys_cypher, _cursor_dirty_query, _cursor_batch_query, CountingFenceLost,
)

class TurnEvidenceClaimsMixin:
    """Scalar/counting dirty scans and counting claims."""

    def list_scalar_dirty_evidence_namespaces(
        self, *, perceiver_version: str, limit: int = 200,
    ) -> list[str]:
        """Namespaces with at least one role=user :TurnEvidence BEYOND the scalar cursor for
        `perceiver_version` (never scalar-consolidated, a different perceiver_version, or evidence past
        the stored `cursor_at`). The :TurnEvidence analogue of PersonalMemoryRepository.
        list_scalar_dirty_namespaces; independent of counter consolidation."""
        rows = self._neo4j.execute(
            _cursor_dirty_query("ScalarConsolidationWatermark"),
            params={"pv": str(perceiver_version), "limit": int(limit), **_silo_params()},
        )
        return [str(r["namespace"]) for r in rows]

    def load_next_scalar_evidence_batch(
        self, namespace: str, *, perceiver_version: str, limit: int = 500,
    ) -> list[dict[str, Any]]:
        """The next page of role=user :TurnEvidence for a namespace AFTER its scalar cursor (for
        `perceiver_version`), oldest first by `(recorded_at, turn_id)`. A cursor stamped by a different
        perceiver_version is IGNORED (reset). Rows are shaped like PersonalMemoryRepository.
        load_next_scalar_batch: `uuid`=turn_id (the G14 grounding anchor), `cursor_at`=recorded_at (the
        monotonic key the caller advances the cursor with), `valid_at`=occurred_at when supplied and
        recorded_at otherwise (the assertion's world time), `content`=raw prompt text. Bounded by
        `limit`.

        valid_at MUST be non-null: a null `valid_at` forces the assertion to
        `learned_fallback` (the perception batch's `learned_at`), which is captured AFTER LLM extraction
        and therefore AFTER the rebuild's `as_of` (captured before extraction) -- so the fold's
        `valid_at <= as_of` filter EXCLUDES the just-learned assertion as "future" and NO View
        materializes on the first (and, absent a re-dirtying event, only) consolidation pass. Both the
        source time and receive-time fallback precede consolidation, so either folds normally."""
        rows = self._neo4j.execute(
            _cursor_batch_query("ScalarConsolidationWatermark"),
            params={"pv": str(perceiver_version), "limit": int(limit),
                    **_silo_params(namespace)},
        )
        return [dict(r) for r in rows]

    def list_counting_dirty_evidence_namespaces(
        self, *, perceiver_version: str, scalar_perceiver_version: str, limit: int = 200,
    ) -> list[str]:
        """Namespaces with at least one role=user :TurnEvidence that the scalar lane has finished
        (at or before its cursor for `scalar_perceiver_version`) and the counting lane has not
        (beyond the counting cursor for `perceiver_version`, or no/other-version counting cursor)."""
        rows = self._neo4j.execute(
            _cursor_dirty_query("CountingConsolidationWatermark", scalar_gated=True),
            params={"pv": str(perceiver_version), "spv": str(scalar_perceiver_version),
                    "limit": int(limit), **_silo_params()},
        )
        return [str(r["namespace"]) for r in rows]

    def list_counting_owed_namespaces(self, *, limit: int = 200) -> list[str]:
        """Watermark keys whose rebuild list is not empty: a re-version retired rows of those
        subjects and no rebuild has completed since. Returned exactly as stored, because the claim
        and the release match that key. Least recently claimed first, so one that keeps failing
        cannot hold the others out of the limit."""
        rows = self._neo4j.execute(
            """
            MATCH (w:CountingConsolidationWatermark)
            WHERE size([s IN coalesce(w.rebuild_subjects, []) WHERE s <> '']) > 0
            RETURN w.group_id AS namespace
            ORDER BY w.last_claim_attempt_at, w.group_id
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [str(r["namespace"]) for r in rows]

    def load_next_counting_evidence_batch(
        self, namespace: str, *, perceiver_version: str, scalar_perceiver_version: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """The next page of role=user :TurnEvidence AFTER the counting cursor and AT OR BEFORE the
        scalar cursor for `scalar_perceiver_version`, oldest first by (recorded_at, turn_id). Row shape
        matches load_next_scalar_evidence_batch. Returns nothing when the scalar watermark is missing
        or stamped by another version (pause, never read ahead of scalars). A counting cursor stamped
        by another counting version is ignored (reset)."""
        rows = self._neo4j.execute(
            _cursor_batch_query("CountingConsolidationWatermark", scalar_gated=True),
            params={"pv": str(perceiver_version), "spv": str(scalar_perceiver_version),
                    "limit": int(limit), **_silo_params(namespace)},
        )
        return [dict(r) for r in rows]

    def claim_counting_namespace(
        self, namespace: str, *, run_id: str, lease_seconds: int, now: str,
    ) -> dict[str, Any] | None:
        """Claim the namespace's counting fence (owner + lease on the watermark node). Returns
        {"incarnation", "epoch", "rebuild_subjects"} or None when another live owner holds it.
        `rebuild_subjects` are subjects a re-version retire left for rebuild (an earlier owner
        stopped before rebuilding them). Never sets the cursor."""
        rows = self._neo4j.execute(
            """
            MERGE (w:CountingConsolidationWatermark {group_id: $ns})
            ON CREATE SET w.incarnation = randomUUID(), w.epoch = 0, w.created_at = datetime($now)
            SET w.last_claim_attempt_at = datetime($now)
            WITH w
            WHERE w.owner IS NULL OR w.lease_expires_at IS NULL
                  OR w.lease_expires_at < datetime($now) OR w.owner = $run_id
            SET w.incarnation = coalesce(w.incarnation, randomUUID()), w.owner = $run_id,
                w.epoch = coalesce(w.epoch, 0) + 1,
                w.lease_expires_at = datetime($now) + duration({seconds: $lease})
            RETURN w.incarnation AS incarnation, w.epoch AS epoch,
                   coalesce(w.rebuild_subjects, []) AS rebuild_subjects
            """,
            params={"ns": namespace, "run_id": str(run_id), "lease": int(lease_seconds),
                    "now": now},
        )
        if not rows:
            return None
        return {"incarnation": str(rows[0]["incarnation"]), "epoch": int(rows[0]["epoch"]),
                "rebuild_subjects": [str(s) for s in (rows[0].get("rebuild_subjects") or []) if s]}

    def renew_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str, epoch: int,
        lease_seconds: int, now: str,
    ) -> bool:
        """Extend the lease; True iff this run still owns the exact (incarnation, epoch) fence."""
        rows = self._neo4j.execute(
            """
            MATCH (w:CountingConsolidationWatermark {group_id: $ns})
            // Lock, then check: an erase or a new owner may commit while this waits.
            SET w.fence_lock = true
            REMOVE w.fence_lock
            WITH w
            WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
            SET w.lease_expires_at = datetime($now) + duration({seconds: $lease})
            RETURN count(w) AS c
            """,
            params={"ns": namespace, "run_id": str(run_id), "inc": str(incarnation),
                    "epoch": int(epoch), "lease": int(lease_seconds), "now": now},
        )
        return bool(rows) and int(rows[0]["c"]) > 0

    def release_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str,
        rebuilt_subjects: list[str] | None = None,
    ) -> None:
        """Drop ownership if this run still holds it; a no-op when the fence is gone or taken.
        `rebuilt_subjects` (rebuilt after this owner's last retire of them) leave the watermark's
        rebuild list; only the owner appends to it, so nothing was added behind this owner."""
        self._neo4j.execute(
            """
            MATCH (w:CountingConsolidationWatermark {group_id: $ns})
            // Lock, then check, as in renew.
            SET w.fence_lock = true
            REMOVE w.fence_lock
            WITH w
            WHERE w.owner = $run_id AND w.incarnation = $inc
            SET w.owner = null, w.lease_expires_at = null,
                w.rebuild_subjects = [s IN coalesce(w.rebuild_subjects, []) WHERE NOT s IN $done]
            """,
            params={"ns": namespace, "run_id": str(run_id), "inc": str(incarnation),
                    "done": [str(s) for s in (rebuilt_subjects or []) if s]},
        )

    def advance_counting_cursor(
        self, namespace: str, *, cursor_at: str, cursor_uuid: str,
        perceiver_version: str, at: str, run_id: str, incarnation: str, epoch: int,
    ) -> None:
        """Advance the namespace's counting cursor to the last TurnEvidence actually processed
        (monotonic recorded_at, never world time), stamping the counting perceiver_version.
        Fenced: raises CountingFenceLost unless this run still owns the watermark node. The fence is
        the `namespace` node; every spelling key of the silo moves, in the same statement (#170)."""
        rows = self._neo4j.execute(
            """
            MATCH (f:CountingConsolidationWatermark {group_id: $ns})
            // Lock, then check, as in renew.
            SET f.fence_lock = true
            REMOVE f.fence_lock
            WITH f
            WHERE f.owner = $run_id AND f.incarnation = $inc AND f.epoch = $epoch
            UNWIND $keys AS k
            MERGE (w:CountingConsolidationWatermark {group_id: k})
            """ + advance_keys_cypher("f") + """
            RETURN count(DISTINCT f) AS c
            """,
            params={"ns": namespace, "cursor_at": cursor_at, "cu": cursor_uuid,
                    "pv": str(perceiver_version), "at": at, "run_id": str(run_id),
                    "inc": str(incarnation), "epoch": int(epoch),
                    **_silo_params(namespace)},
        )
        if not rows or int(rows[0]["c"]) < 1:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during advance_counting_cursor")
