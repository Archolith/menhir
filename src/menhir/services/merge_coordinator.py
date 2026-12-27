"""MergeCoordinator -- the durable saga for a destructive entity merge (plan Phase 4).

The legacy path deleted the absorbed node and THEN wrote a best-effort, failure-swallowing telemetry
row. A crash (or a telemetry failure) between those two steps destroyed the node with no durable
snapshot: unrecoverable. This coordinator inverts that order and makes the operation replayable:

    ELIGIBLE   fail-closed policy recheck on current graph state (invariant 7)
    SNAPSHOT   complete, versioned, checksummed state of BOTH identities (invariant: lossless)
    PREPARED   commit the journal row -- WITH the snapshot -- before touching the graph (invariant 3)
    MUTATE     idempotent merge stamped with op_id
    VERIFY     compare the complete observed after-state to the one frozen at PREPARE
    COMMITTED  only on an exact match; anything else is NEEDS_REVIEW (invariant 5)
    RECONCILE  replay any row left PREPARED by a crash; drift is quarantined, never auto-repaired

If PREPARE fails, the graph is NOT mutated -- the merge abstains. That is the whole point: a merge
may only proceed once its recovery snapshot is durable.

Fencing: the journal's unresolved-key index is keyed on the normalized PAIR key, so while a merge is
PREPARED or NEEDS_REVIEW no competing merge of the same pair can be prepared (invariant 14).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid as uuidlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from typing import Any, Protocol

from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms
from menhir.domain.merge_identity import pair_key as _pair_key
from menhir.infrastructure import merge_pair_decisions as mpd
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.correlation_queries_merge import MERGE_REFUSED_BY_FENCE
from menhir.infrastructure.departed_subjects import departures_from_snapshot_node
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.services import auto_mutation_policy as amp
from menhir.services.saga_writer_heartbeat import owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    close_after_failed_mutation,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.services.saga_reconcile_outcomes import (
    CLOSED_UNAPPLIED,
    DRIFTED,
    FAILED,
    REPLAYED,
    SKIP,
    SKIPPED,
    STALE,
    WOULD_FAIL,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
    summarize_outcomes,
)
from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.services.saga_erasure_epoch import (
    EPOCH_KEY,
    ERASED_SINCE_PREPARE,
    REFUSED_BY_FENCE,
    epoch_moved,
    stored_epoch,
)

logger = logging.getLogger(__name__)


#: Stable abstention reason code (invariant 15). Surfaced so observe-mode reporting can count
#: high-degree hubs that would become unmergeable BEFORE the limit is enforced in anger.
MERGE_SNAPSHOT_TOO_LARGE = "MERGE_SNAPSHOT_TOO_LARGE"
#: A replayed merge closed unapplied because an erase may have run since PREPARE.
MERGE_ERASED_SINCE_PREPARE = "MERGE_ERASED_SINCE_PREPARE"

#: An operator's approved merge was superseded by a later decision (or its decision_id is stale)
#: before the saga could apply it. The request is closed FAILED with nothing mutated.
APPROVAL_SUPERSEDED = "APPROVAL_SUPERSEDED"

#: Invariant I4: the durable pair-decision store could not be read, so no merge may proceed.
#: Fails closed -- the switch is never bypassed on a store error, and gate 2 closes the op FAILED.
DECISION_STORE_UNAVAILABLE = "DECISION_STORE_UNAVAILABLE"

#: The operator-decision enum stored in ``merge_pair_decisions``.
_APPROVED = mpd.APPROVED
_KEEP_SEPARATE = mpd.KEEP_SEPARATE


class MergeDrift(RuntimeError):
    """The graph is in neither the expected before-state nor the expected after-state."""


class MergeGraphAdapter(Protocol):
    """The narrow graph surface the coordinator needs."""

    def evaluate_merge_eligibility(self, survivor_uuid: str, absorbed_uuid: str) -> Any: ...
    def capture_merge_snapshot(
        self, survivor_uuid: str, absorbed_uuid: str, *, similarity: float | None = ...
    ) -> dict[str, Any]: ...
    def fetch_merge_state(self, survivor_uuid: str, absorbed_uuid: str) -> dict[str, Any]: ...
    def read_merge_copy_epoch(self, survivor_uuid: str) -> int | None: ...
    def merge_copy_refusal(
        self, survivor_uuid: str, absorbed_uuid: str, *, read_epoch: int
    ) -> str | None: ...
    def merge_entity(
        self, survivor_uuid: str, absorbed_uuid: str, *, similarity: float, read_epoch: int,
        operation_id: str | None = ..., expected_fact_uuids: list[str] | None = ...,
        expected_mention_surfaces: list[str] | None = ...,
    ) -> dict[str, Any]: ...




def _snapshot_fact_uuids(snapshot_json: str | None, survivor_uuid: str) -> list[str] | None:
    """The moved-fact uuids recorded in a PREPARE snapshot, as unmerge will read them.

    None when there is no loadable snapshot: unmerge then refuses anyway, so there is no inverse
    for the merge's fact-set guard to keep consistent.
    """
    if not snapshot_json:
        return None
    try:
        body = ms.load_snapshot(ms.loads(snapshot_json))
        return ms.moved_fact_uuids(ms.decode_node(body["absorbed"]), survivor_uuid=survivor_uuid)
    except (TypeError, ValueError, KeyError, ms.SnapshotSchemaError):
        return None


def _snapshot_mention_surface_tokens(snapshot_json: str | None) -> list[str] | None:
    """MENTIONS surface tokens from a PREPARE snapshot; None when it cannot be loaded.

    Computed at apply time from the journal row, never stored in ``request_json`` (not erasable).
    """
    if not snapshot_json:
        return None
    try:
        body = ms.load_snapshot(ms.loads(snapshot_json))
        return ms.mention_surface_tokens(
            ms.decode_node(body["survivor"]), ms.decode_node(body["absorbed"])
        )
    except (TypeError, ValueError, KeyError, ms.SnapshotSchemaError):
        return None


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _lineage_union(lineage: Sequence[str] | None, own_uuid: str) -> tuple[str, ...]:
    """A node's lineage with its OWN uuid always present.

    The eligibility result fills the lineages on ALLOWED results only, and a minimal adapter may
    leave them empty. Adding the pair's own two uuids here means the direct pair is still checked
    at gate 1 and gate 2 even when the lineage fields came back empty.
    """
    return (own_uuid, *(str(u) for u in (lineage or ())))


def pair_key(survivor_uuid: str, absorbed_uuid: str) -> str:
    """Order-independent pair identity, so a reversed-direction merge of the same two nodes is
    fenced by the same journal key.

    Thin re-export of :func:`menhir.domain.merge_identity.pair_key`, kept here so existing importers
    (``from menhir.services.merge_coordinator import pair_key``) are unaffected.
    """
    return _pair_key(survivor_uuid, absorbed_uuid)


def merge_state_fingerprint(state: dict[str, Any], *, op_id: str) -> str:
    """Fingerprint the material state of THIS pair's absorption.

    Deliberately keyed on pair-specific facts only: the absorbed node is gone AND the survivor's
    lineage records THIS absorbed uuid (``fetch_merge_state`` computes ``lineage_recorded`` as
    ``$absorbed IN survivor.merged_from``). Together those uniquely identify this exact absorption,
    and the journal's pair fence already prevents a competing operation from performing it.

    ``last_merge_op_id`` is deliberately NOT fingerprinted. It is a survivor-GLOBAL "who touched me
    last" stamp, so folding it in made the check over-strict: when a second merge absorbed a
    different node into the same survivor, it overwrote the stamp and the first op's after-state
    check failed -- quarantining a merge that had actually SUCCEEDED. It remains on the node (and in
    the diagnostics) as an idempotency aid and audit breadcrumb, never as a correctness gate.

    ``op_id`` is retained in the signature for call-site symmetry and future diagnostics.
    """
    return hashlib.sha256(
        _canonical(
            {
                "survivor_present": bool(state.get("survivor_present")),
                "absorbed_present": bool(state.get("absorbed_present")),
                "lineage_recorded": bool(state.get("lineage_recorded")),
            }
        ).encode("utf-8")
    ).hexdigest()


@dataclass
class MergeCoordinator:
    """The ONLY sanctioned destructive-merge entry point."""

    graph_adapter: MergeGraphAdapter
    journal: GraphOperationsJournal
    decisions: mpd.MergePairDecisionStore = field(default_factory=mpd.MergePairDecisionStore)

    def __post_init__(self) -> None:
        self.journal._ensure_ready()
        self.decisions.ensure_ready()

    # ------------------------------------------------------------------ public API
    def merge(
        self, *, survivor_uuid: str, absorbed_uuid: str, similarity: float
    ) -> dict[str, Any]:
        """Run the merge saga. Returns a structured result; never partially mutates.

        Abstains (``merged=0`` + ``reason``) when the pair is ineligible, when the snapshot cannot be
        built, or when PREPARE fails (e.g. the pair is fenced by an unresolved operation).

        Automatic merging is gated by MENHIR_AUTO_MERGE_MODE: unless "on", an eligible pair is not
        merged and nothing is snapshotted or journaled; "propose" records a pending proposal.
        """
        # (1) Fail-closed eligibility on CURRENT state. Discovery is not authorization.
        eligibility = self.graph_adapter.evaluate_merge_eligibility(survivor_uuid, absorbed_uuid)
        if not eligibility.allowed:
            return {"merged": 0, "reason": eligibility.reason_code,
                    "diagnostics": eligibility.diagnostics}
        # (1b) The journal half of the PREVIOUSLY_UNMERGED veto (#939); the node stamp half is in
        # the eligibility policy. An operator unmerge of this pair is never undone automatically.
        unmerge_ops = self.journal.pair_unmerge_op_ids(pair_key(survivor_uuid, absorbed_uuid))
        if unmerge_ops:
            return {"merged": 0, "reason": me.PREVIOUSLY_UNMERGED,
                    "diagnostics": {"source": "journal", "op_ids": list(unmerge_ops)}}

        # (1c) GATE 1 -- the durable keep-separate decision (invariant I3). BEFORE the mode
        # check, so no mode can bypass it: a pair an operator kept apart is never merged
        # automatically. Nothing is journaled and no proposal is recorded. The direct pair's own
        # keep_separate row is caught here (its own uuids are in the lineages).
        veto = self._lineage_veto(eligibility, survivor_uuid, absorbed_uuid)
        if veto is not None:
            return veto

        mode = amp.auto_merge_mode()
        if mode != "on":
            return self._declined(mode, survivor_uuid, absorbed_uuid, similarity)

        return self._run_saga(
            survivor_uuid=survivor_uuid, absorbed_uuid=absorbed_uuid, similarity=similarity
        )

    def approve_merge(
        self, *, survivor_uuid: str, absorbed_uuid: str, similarity: float | None = None
    ) -> dict[str, Any]:
        """Operator-approved merge. Bypasses the automatic-merge switch for THIS pair only.

        Everything else still applies (invariant I2): eligibility, PREVIOUSLY_UNMERGED, the snapshot
        ceiling, the pair fence and the mutation-time predicates. Order is load-bearing:

        1. eligibility and the journal half of PREVIOUSLY_UNMERGED run FIRST, so an ineligible pair
           is refused before anything is written and any stored decision is left untouched;
        2. a lineage-crossing keep_separate OTHER than the direct pair's own row refuses the merge
           (KEPT_SEPARATE) with the blocking pair's uuids in diagnostics;
        3. the approval is recorded durably, then the shared saga runs carrying
           ``operator_approval={"decision_id": ...}``.

        An explicit approval supersedes the direct pair's own earlier keep_separate. ``similarity``
        is an audit number: with none supplied it is recorded as 0.0, never invented.
        """
        # (1) Eligibility first: an ineligible pair must not disturb a stored decision.
        eligibility = self.graph_adapter.evaluate_merge_eligibility(survivor_uuid, absorbed_uuid)
        if not eligibility.allowed:
            return {"merged": 0, "reason": eligibility.reason_code,
                    "diagnostics": eligibility.diagnostics}
        unmerge_ops = self.journal.pair_unmerge_op_ids(pair_key(survivor_uuid, absorbed_uuid))
        if unmerge_ops:
            return {"merged": 0, "reason": me.PREVIOUSLY_UNMERGED,
                    "diagnostics": {"source": "journal", "op_ids": list(unmerge_ops)}}

        # (2) A keep_separate row crossing the two lineages -- but NOT the direct pair's own row --
        # refuses: an approval supersedes this pair's own decision, never a decision about a
        # sub-identity it has absorbed.
        veto = self._lineage_veto(
            eligibility, survivor_uuid, absorbed_uuid, exclude_direct_pair=True
        )
        if veto is not None:
            return veto

        # (3) Record the approval durably, then run the shared saga carrying its decision id.
        try:
            decision_id = self.decisions.record(survivor_uuid, absorbed_uuid, _APPROVED)
        except Exception as exc:  # noqa: BLE001 -- I4: fail closed if the decision store is down
            logger.warning("approve_merge %s <- %s: decision store unavailable: %s",
                           survivor_uuid, absorbed_uuid, exc)
            return {"merged": 0, "reason": DECISION_STORE_UNAVAILABLE,
                    "diagnostics": {"error": str(exc)}}

        return self._run_saga(
            survivor_uuid=survivor_uuid, absorbed_uuid=absorbed_uuid,
            similarity=0.0 if similarity is None else float(similarity),
            operator_approval={"decision_id": decision_id},
        )

    def keep_separate(self, uuid_a: str, uuid_b: str) -> dict[str, Any]:
        """Record an operator decision to keep a pair apart. Durable FIRST, then report.

        The decision is written before the journal is read, so the operator's intent survives even if
        the honest reporting below fails. The reads that follow are bounded, per-pair and newest-first
        (``merge_rows_for_pair``): an older merge of THIS pair is found even behind a large backlog of
        unrelated merged pairs, and no listing can hide it behind a 1000-row page.

        * ``in_flight_op_id`` -- the newest PREPARED/NEEDS_REVIEW merge op for the pair, if any.
        * ``already_merged_op_id`` -- the newest COMMITTED merge op, reported ONLY when the pair has
          not been unmerged (``pair_unmerge_op_ids`` empty). A committed merge whose unmerge already
          committed is a pair that was split again and will never be merged automatically, so it is
          NOT reported as "already merged".

        On success the pair's ``merge_proposal`` row is dropped ONLY if its stored survivor/absorbed
        are still this pair: the row is keyed per absorbed node, so it may by now name a different
        survivor.
        """
        decision_id = self.decisions.record(uuid_a, uuid_b, _KEEP_SEPARATE)

        key = pair_key(uuid_a, uuid_b)
        result: dict[str, Any] = {"decision_id": decision_id, "pair_key": key}
        in_flight_rows = self.journal.merge_rows_for_pair(
            key, states=("PREPARED", "NEEDS_REVIEW"), limit=1000
        )
        if in_flight_rows:
            result["in_flight_op_id"] = str(in_flight_rows[0]["op_id"])
        # A pair that was unmerged can never merge again, so its earlier committed merge does not
        # make the pair "already merged" now.
        if not self.journal.pair_unmerge_op_ids(key):
            committed_rows = self.journal.merge_rows_for_pair(key, states=("COMMITTED",), limit=1000)
            if committed_rows:
                result["already_merged_op_id"] = str(committed_rows[0]["op_id"])

        # Drop the proposal row only if it still names THIS pair's survivor/absorbed (survivor is
        # the row's source_uuid). A row that now names a different survivor is left alone.
        try:
            from menhir.infrastructure.pending_actions import PendingActionStore

            store = PendingActionStore()
            store.complete_if_source(uuid_a, amp.MERGE_PROPOSAL, uuid_b)
            store.complete_if_source(uuid_b, amp.MERGE_PROPOSAL, uuid_a)
        except Exception:
            logger.warning("keep_separate %s / %s: could not drop proposal", uuid_a, uuid_b,
                           exc_info=True)
        return result

    def clear_decision(self, uuid_a: str, uuid_b: str) -> bool:
        """Remove the direct pair's stored decision. Returns True if a row was deleted."""
        return self.decisions.clear(uuid_a, uuid_b)

    # ------------------------------------------------------------------ lineage gate
    def _lineage_veto(
        self,
        eligibility: me.MergeEligibility,
        survivor_uuid: str,
        absorbed_uuid: str,
        *,
        exclude_direct_pair: bool = False,
    ) -> dict[str, Any] | None:
        """The keep-separate lineage gate against a just-read eligibility result.

        Returns a ``KEPT_SEPARATE`` abstention dict when an operator decision forbids joining these
        two merged trees, else None. A store read failure fails closed (I4).

        The two uuids are passed explicitly and always added to the lineages, so the direct pair is
        checked even when the eligibility result carries empty lineage fields (an allowed result
        from a minimal adapter, or the gate-2 fallback).

        ``exclude_direct_pair`` drops ONLY the direct pair's own row -- the one whose ``pair_key``
        equals ``pair_key(survivor_uuid, absorbed_uuid)`` -- which an explicit approval is allowed
        to supersede. Every other row the lineage read returns crosses the two trees and stays a
        veto: "one uuid in each lineage" is true of every row that read returns, so it cannot be
        what identifies the direct pair.
        """
        direct_key = pair_key(survivor_uuid, absorbed_uuid)
        try:
            rows = self.decisions.kept_separate_between(
                _lineage_union(eligibility.survivor_lineage, survivor_uuid),
                _lineage_union(eligibility.absorbed_lineage, absorbed_uuid),
            )
        except Exception as exc:  # noqa: BLE001 -- I4: fail closed
            logger.warning("merge lineage veto: decision store unavailable: %s", exc)
            return {"merged": 0, "reason": DECISION_STORE_UNAVAILABLE,
                    "diagnostics": {"error": str(exc)}}
        if exclude_direct_pair:
            rows = [r for r in rows if str(r.get("pair_key")) != direct_key]
        if not rows:
            return None
        blocking = sorted({r["pair_key"] for r in rows})
        return {"merged": 0, "reason": me.KEPT_SEPARATE, "diagnostics": {"blocking_pairs": blocking}}

    def _gate2_decision(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Gate 2: re-check the durable pair decision against CURRENT state before mutating.

        Returns an abstention dict to close the op FAILED, or None to proceed.

        * A request carrying ``operator_approval`` (I1): the switch is bypassed only if the direct
          pair's row is still ``approved`` with the SAME ``decision_id``. A superseded approval, or
          one whose row was replaced, is ``APPROVAL_SUPERSEDED``. A lineage-crossing keep_separate
          other than this pair's own row is ``KEPT_SEPARATE``.
        * A request with NO ``operator_approval`` -- an automatic merge, including a row PREPARED by
          an older version -- keeps the automatic lineage check: any keep_separate crossing the two
          lineages (the direct pair's own row included) is ``KEPT_SEPARATE``.

        The eligibility read RAISES through (I4): nothing has been mutated at this point, so a read
        failure leaves the row PREPARED for the reconciler, exactly as a ``fetch_merge_state``
        failure does in ``_classify_replay``. There is deliberately NO fallback eligibility object;
        substituting empty lineages for the real ones would run the lineage check against the direct
        pair only and fail OPEN.

        An eligibility that is no longer allowed is reported to the caller rather than returned as a
        final abstention, so the caller proves the graph state first: the pair could become allowed
        in between with the lineage unchecked, and a stalled earlier owner of this SAME op may
        already have applied the merge.
        """
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])
        approval = request.get("operator_approval")
        # Re-read eligibility for CURRENT lineages. This read is trusted and RAISES through (I4);
        # nothing is mutated yet, so the row simply stays PREPARED for the reconciler.
        eligibility = self.graph_adapter.evaluate_merge_eligibility(survivor_uuid, absorbed_uuid)
        if not eligibility.allowed:
            # Report it: the caller (``_gate2_and_mode_abstention``) proves the graph state via
            # ``_adjudicate_abstention`` before closing the op -- never a direct FAILED, and never a
            # call to ``merge_entity``.
            return {
                "merged": 0,
                "reason": eligibility.reason_code,
                "eligibility_not_allowed": True,
            }

        if approval is not None:
            try:
                row = self.decisions.get(survivor_uuid, absorbed_uuid)
            except Exception as exc:  # noqa: BLE001 -- I4
                logger.warning("gate 2 %s <- %s: decision store unavailable: %s",
                               survivor_uuid, absorbed_uuid, exc)
                return {"merged": 0, "reason": DECISION_STORE_UNAVAILABLE,
                        "diagnostics": {"error": str(exc)}}
            current = str((row or {}).get("decision_id") or "")
            expected = str(approval.get("decision_id") or "")
            if not row or row.get("decision") != _APPROVED or current != expected:
                return {"merged": 0, "reason": APPROVAL_SUPERSEDED,
                        "diagnostics": {"approved_decision_id": expected}}
            veto = self._lineage_veto(
                eligibility, survivor_uuid, absorbed_uuid, exclude_direct_pair=True
            )
            return veto

        return self._lineage_veto(eligibility, survivor_uuid, absorbed_uuid)

    def _gate2_and_mode_abstention(
        self,
        request: dict[str, Any],
        *,
        owner_token: str,
        expected_before: str | None,
        expected_after: str | None,
    ) -> dict[str, Any] | None:
        """Gate 2 plus the automatic-merge switch, re-read immediately before the mutation.

        Returns the abstention dict to hand back to the caller (the op already closed FAILED, so
        the pair fence is released), or None to proceed with the mutation. Both refusals journal
        exactly as they did inline: gate 2 closes the op FAILED with its own reason, and a switch
        that is no longer ``on`` closes it FAILED with the declined reason.

        The one exception is an eligibility that is no longer allowed: that is routed through
        ``_adjudicate_abstention`` (which proves the graph state first) rather than closed FAILED
        directly. A stalled earlier owner of THIS op may already have applied it, and the pair could
        become allowed in between -- so neither ``merge_entity`` nor a bare ``mark_failed`` is safe
        on an unchecked claim.
        """
        op_id = str(request["op_id"])
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])

        gate2 = self._gate2_decision(request)
        if gate2 is not None:
            if gate2.pop("eligibility_not_allowed", False):
                # Not eligible any more: prove the graph state before deciding anything. Nothing was
                # mutated by this writer, so this either closes FAILED (still at before-state) or
                # commits (already at THIS op's after-state).
                return self._adjudicate_abstention(
                    request, gate2,
                    expected_before=expected_before, expected_after=expected_after,
                    owner_token=owner_token,
                )
            self.journal.mark_failed(
                op_id, reason=str(gate2.get("reason") or "GATE2_ABSTAINED"),
                owner_token=owner_token,
            )
            gate2["op_id"] = op_id
            return gate2

        # The switch is re-read here, immediately before the mutation, so a flip after PREPARE (or a
        # crash replay under a stricter mode) cannot merge. The graph is still at expected_before,
        # so close the op unapplied: FAILED is terminal and releases the pair fence.
        # A current operator approval (validated by gate 2 above) bypasses ONLY this switch (I1/I2).
        if request.get("operator_approval") is not None:
            return None
        mode = amp.auto_merge_mode()
        if mode != "on":
            declined = self._declined(
                mode, survivor_uuid, absorbed_uuid, float(request["similarity"])
            )
            self.journal.mark_failed(
                op_id, reason=f"automatic merge not enabled: {declined['reason']}",
                owner_token=owner_token,
            )
            declined["op_id"] = op_id
            return declined
        return None

    @staticmethod
    def _declined(
        mode: str, survivor_uuid: str, absorbed_uuid: str, similarity: float
    ) -> dict[str, Any]:
        """Result for a merge the automatic-merge switch did not allow. Mutates nothing."""
        if mode == "propose":
            amp.record_proposals(amp.MERGE_PROPOSAL, [(
                absorbed_uuid, survivor_uuid,
                amp.proposal_context(
                    amp.AUTO_MERGE_PROPOSED, "merge", similarity=float(similarity)
                ),
            )])
            return {"merged": 0, "reason": amp.AUTO_MERGE_PROPOSED}
        return {"merged": 0, "reason": amp.AUTO_MERGE_OFF}

    # ------------------------------------------------------------------ the saga driver
    def _run_saga(
        self,
        *,
        survivor_uuid: str,
        absorbed_uuid: str,
        similarity: float,
        operator_approval: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The shared snapshot -> PREPARE -> apply body, used by ``merge`` and ``approve_merge``.

        The ONLY difference between an automatic merge and an approved one is the optional
        ``operator_approval`` carried into the request; everything else is identical, which is why
        the two entries share this body rather than each maintaining a copy.
        """
        op_id = uuidlib.uuid4().hex

        # Both are read BEFORE any text of the pair (ADR 0028): the epoch admits the graph
        # write, the watermark admits the journal row that stores the snapshot.
        read_epoch = self.graph_adapter.read_merge_copy_epoch(survivor_uuid)
        watermark = self.journal.read_erasure_watermark()

        # Complete recovery snapshot BEFORE anything destructive. If it cannot be built or
        # serialized, abstain -- never truncate, never merge without a durable inverse.
        try:
            snapshot = self.graph_adapter.capture_merge_snapshot(
                survivor_uuid, absorbed_uuid, similarity=similarity
            )
            # dumps() enforces the documented size ceiling and raises rather than truncating.
            snapshot_json = ms.dumps(snapshot)
        except ms.SnapshotTooLargeError as exc:
            # Invariant 15: a high-degree hub whose snapshot cannot be stored WHOLE is not merged.
            # Truncating would silently destroy the inverse the snapshot exists to guarantee.
            logger.warning(
                "merge %s <- %s abstained: snapshot too large (%d bytes > %d limit)",
                survivor_uuid, absorbed_uuid, exc.size_bytes, exc.limit,
            )
            return {
                "merged": 0,
                "reason": MERGE_SNAPSHOT_TOO_LARGE,
                "diagnostics": {"snapshot_bytes": exc.size_bytes, "limit_bytes": exc.limit},
            }
        except ms.SnapshotSchemaError as exc:
            logger.warning("merge %s <- %s abstained: snapshot failed: %s",
                           survivor_uuid, absorbed_uuid, exc)
            return {"merged": 0, "reason": "SNAPSHOT_FAILED", "diagnostics": {"error": str(exc)}}

        before = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        request: dict[str, Any] = {
            "op_id": op_id,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "similarity": float(similarity),
            "requested_at": _utc_now_iso(),
            EPOCH_KEY: read_epoch,
            "expected_before_sha256": merge_state_fingerprint(before, op_id=op_id),
            # Durable with the snapshot: the merge moves only these facts, so a crash-replay hours
            # later cannot move facts the unmerge would not move back.
            "expected_fact_uuids": _snapshot_fact_uuids(snapshot_json, survivor_uuid),
        }
        if operator_approval is not None:
            # Durable in the journaled request: gate 2 re-reads it and requires the SAME decision_id
            # to still be current, so a superseded approval cannot merge on replay (I1).
            request["operator_approval"] = operator_approval
        # The state a successful merge produces: absorbed gone, survivor present, lineage recorded,
        # and stamped with THIS op. Frozen at PREPARE so a replay can recognize its own work.
        expected_after = merge_state_fingerprint(
            {
                "survivor_present": True,
                "absorbed_present": False,
                "lineage_recorded": True,
                "last_merge_op_id": op_id,
            },
            op_id=op_id,
        )

        token = oo.new_claim_token()

        # PREPARED -- the snapshot becomes durable HERE, before any mutation (invariant 3).
        # The absorbed node's namespace is recorded in the same transaction (#895): the journal
        # row is keyed by uuid only, and once the merge lands the node is gone from the graph.
        absorbed_node = snapshot["body"]["absorbed"]
        try:
            departures = departures_from_snapshot_node(absorbed_node)
            self.journal.prepare(
                operation_kind="ENTITY_MERGE",
                request_json=_canonical(request),
                target_uuid=absorbed_uuid,
                target_key=pair_key(survivor_uuid, absorbed_uuid),
                before_snapshot_json=snapshot_json,
                expected_after_sha256=expected_after,
                op_id=op_id,
                owner_token=token,
                erasure_watermark=watermark,
                departures=departures,
            )
        except Exception as exc:  # noqa: BLE001 -- includes GraphOperationError (pair fenced)
            logger.warning("merge %s <- %s abstained: PREPARE failed: %s",
                           survivor_uuid, absorbed_uuid, exc)
            return {"merged": 0, "reason": "PREPARE_FAILED", "diagnostics": {"error": str(exc)}}

        return self._apply(request, owner_token=token)

    # ------------------------------------------------------------------ the saga body
    def _classify_replay(self, request: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Classify a PREPARED request WITHOUT mutating anything (the observation contract).

        Returns ``(outcome, diagnostics)`` drawn from the shared saga-reconcile vocabulary, so a
        dry-run and a live replay reach identical decisions. This is pure decision: it performs no
        journal writes, no graph mutation, and no attempt recording, so a dry-run can trust it as a
        faithful forecast of live behaviour.
        """
        op_id = str(request["op_id"])
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])
        row = self.journal.get(op_id) or {}
        expected_after = row.get("expected_after_sha256")
        expected_before = request.get("expected_before_sha256")

        # The refusal is read BEFORE the state: a seal moves the epoch under the same lock as the
        # write, so a state read after "epoch moved" includes any write that got in first.
        epoch = stored_epoch(request)
        refusal = self.graph_adapter.merge_copy_refusal(
            survivor_uuid, absorbed_uuid,
            read_epoch=-1 if epoch is None else epoch,
        )
        observed = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        observed_fp = merge_state_fingerprint(observed, op_id=op_id)

        diag: dict[str, Any] = {
            "op_id": op_id,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "observed": observed,
            "observed_fp": observed_fp,
            "expected_before": expected_before,
            "expected_after": expected_after,
        }

        # Already applied by an attempt that crashed before COMMITTED: the survivor carries THIS
        # op's marker, so replaying is a no-op.
        if expected_after and observed_fp == expected_after:
            return (WOULD_MARK_ALREADY_APPLIED, diag)

        # Not applied, and an erase may have run since PREPARE: the snapshot may hold erased
        # text, so the row is closed unapplied. Decided before the before-state comparison,
        # which would quarantine it and keep the erase unfinished.
        if (
            observed.get("survivor_present")
            and not observed.get("lineage_recorded")
            and refusal == "epoch_moved"
        ):
            diag["observed_error"] = ERASED_SINCE_PREPARE
            diag["fence_reason"] = refusal
            return (WOULD_FAIL, diag)

        # No frozen precondition -> fail closed, matching the sibling coordinators (CF-21). The
        # before-state cannot be verified, so the row is quarantined; this is a missing precondition,
        # not drift -- no competing writer was observed, so do not report one.
        if expected_before is None:
            diag["observed_error"] = (
                "request has no expected_before_sha256; cannot verify precondition"
            )
            return (WOULD_NEEDS_REVIEW, diag)

        # Neither expected state -> quarantine. A background replay must never paper over a graph
        # that some other writer changed.
        if observed_fp != expected_before:
            diag["observed_error"] = (
                f"merge drift: observed={observed_fp} expected_before={expected_before} "
                f"expected_after={expected_after} state={observed}"
            )
            return (WOULD_NEEDS_REVIEW, diag)

        if refusal is not None:
            diag["observed_error"] = f"{REFUSED_BY_FENCE} ({refusal})"
            diag["fence_reason"] = refusal
            return (WOULD_FAIL, diag)

        return (WOULD_REPLAY, diag)

    def classify_prepared_row(self, row: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """Classify ONE PREPARED journal row. Pure: performs no durable mutation.

        Single classification entry point shared by a direct ``reconcile(dry_run=True)``
        and the CF-20b dispatcher so the two can never disagree. Returns
        ``(outcome, diagnostics)`` drawn from the shared saga-reconcile vocabulary. A
        malformed row never propagates: one bad old row must not abort a scan and hide
        every newer row behind it.
        """
        if row.get("operation_kind") != "ENTITY_MERGE":
            return (SKIP, {})
        try:
            request = json.loads(row["request_json"])
        except (TypeError, ValueError, KeyError):
            return (WOULD_NEEDS_REVIEW, {"observed_error": "unparseable request_json"})
        # Narrow on purpose: these are the shapes a malformed ROW produces (a legacy row missing a
        # field the classifier reads). A graph outage is NOT a row defect, and folding it in here
        # would let a caller that acts on this outcome quarantine a perfectly good row over a
        # transient failure. The dispatcher catches the rest, so an observe pass still cannot die.
        try:
            return self._classify_replay(request)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            return (WOULD_NEEDS_REVIEW, {
                "observed_error": f"unclassifiable row: {type(exc).__name__}: {exc}",
            })

    def _apply(self, request: dict[str, Any], *, owner_token: str) -> dict[str, Any]:
        """Run the saga body under this process's ownership heartbeat (CF-211 part 2).

        The heartbeat is what lets a reconciler tell "still running here" from "crashed midway": it
        renews the claim on a thread, independently of the blocking driver call, and publishes a
        revocation predicate that stops any further statement being dispatched once the claim is
        lost. Wrapping the whole body means the claim is held from PREPARE through the terminal
        journal transition, which is the interval a reconciler must not replay across.

        The TTL is derived for ENTITY_MERGE specifically, so its statement count -- not a shared
        constant -- determines how long an expired claim takes to become recoverable.
        """
        with owned_mutation(
            self.journal, str(request["op_id"]), operation_kind="ENTITY_MERGE",
            owner_token=owner_token,
        ):
            return self._apply_owned(request, owner_token=owner_token)

    def _settle_applied(self, op_id: str, *, owner_token: str) -> dict[str, Any]:
        """Commit a row whose merge is already in the graph."""
        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=False,
            observed="merge already applied; survivor carries this op's marker",
        )
        done = {"merged": 1, "replayed": True, "op_id": op_id}
        if settled == COMPLETED_BY_OTHER_OWNER:
            done["completed_by_other_owner"] = True
        return done

    def _apply_owned(self, request: dict[str, Any], *, owner_token: str) -> dict[str, Any]:
        """Mutate + verify for a PREPARED request. Used by BOTH the first attempt and replay, so a
        replay can never diverge from the original path."""
        op_id = str(request["op_id"])
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])

        outcome, diag = self._classify_replay(request)
        expected_before = diag["expected_before"]
        expected_after = diag["expected_after"]

        # Already applied by an attempt that crashed before COMMITTED: the survivor carries THIS
        # op's marker, so replaying is a no-op.
        if outcome == WOULD_MARK_ALREADY_APPLIED:
            return self._settle_applied(op_id, owner_token=owner_token)

        if outcome == WOULD_FAIL:
            self.journal.mark_failed(
                op_id, reason=diag["observed_error"], owner_token=owner_token
            )
            erased = diag["observed_error"] == ERASED_SINCE_PREPARE
            return {
                "merged": 0,
                "reason": MERGE_ERASED_SINCE_PREPARE if erased else MERGE_REFUSED_BY_FENCE,
                "op_id": op_id,
            }

        # Neither expected state -> quarantine. A background replay must never paper over a graph
        # that some other writer changed.
        #
        # The raised message carries the SAME reason as the journal row (CF-210). Hardcoding
        # "neither the expected before- nor after-state" described drift for the
        # missing-precondition case too, which is the misreport this finding is about -- an
        # operator reading it goes hunting for a competing writer that was never there.
        if outcome == WOULD_NEEDS_REVIEW:
            self.journal.mark_needs_review(
                op_id,
                observed_error=diag["observed_error"],
                owner_token=owner_token,
            )
            raise MergeDrift(
                f"merge {survivor_uuid} <- {absorbed_uuid} (op {op_id}): "
                f"{diag['observed_error']}; NOT mutating"
            )

        # GATE 2 and the automatic-merge switch, both re-read against CURRENT state right
        # before the mutation. Every refusal here closes the op FAILED exactly as the declined
        # path does (terminal, releases the pair fence).
        abstained = self._gate2_and_mode_abstention(
            request, owner_token=owner_token,
            expected_before=expected_before, expected_after=expected_after,
        )
        if abstained is not None:
            return abstained

        # Expected before-state -> mutate. merge_entity re-checks eligibility itself and repeats the
        # material predicates inside the mutation, so a change in this window still fails closed.
        expected_facts = request.get("expected_fact_uuids")
        if expected_facts is None:
            # A row PREPAREd before requests carried the set: read it from the row's own snapshot.
            expected_facts = _snapshot_fact_uuids(
                (self.journal.get(op_id) or {}).get("before_snapshot_json"), survivor_uuid
            )
        expected_surfaces = _snapshot_mention_surface_tokens(
            (self.journal.get(op_id) or {}).get("before_snapshot_json")
        )
        try:
            result = self.graph_adapter.merge_entity(
                survivor_uuid, absorbed_uuid, similarity=float(request["similarity"]),
                # -1 matches no epoch: a request without one is never admitted.
                read_epoch=-1 if (epoch := stored_epoch(request)) is None else epoch,
                operation_id=op_id, expected_fact_uuids=expected_facts,
                expected_mention_surfaces=expected_surfaces,
            )
        except Exception as exc:  # noqa: BLE001
            close_after_failed_mutation(
                self.journal, op_id, owner_token=owner_token, exc=exc,
                prove_before=lambda: expected_before is not None
                and merge_state_fingerprint(
                    self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid),
                    op_id=op_id,
                ) == expected_before,
            )
            raise

        if not result.get("merged"):
            return self._adjudicate_abstention(
                request, result, expected_before=expected_before, expected_after=expected_after,
                owner_token=owner_token,
            )

        # VERIFY the complete after-state. Only an exact match may COMMIT (invariant 5).
        after = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        actual = merge_state_fingerprint(after, op_id=op_id)
        if expected_after and actual != expected_after:
            quarantine_after_graph_work(
                self.journal, op_id,
                observed_error=f"after-state mismatch expected={expected_after} actual={actual} "
                               f"state={after}",
                owner_token=owner_token,
            )
            raise MergeDrift(
                f"merge after-state drift for {survivor_uuid} <- {absorbed_uuid} (op {op_id})"
            )

        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=True,
            observed=f"merge verified after-state={actual}",
        )
        amp.complete_proposals(amp.MERGE_PROPOSAL, [absorbed_uuid])
        self._drop_reverse_proposal(survivor_uuid, absorbed_uuid)
        out = dict(result)
        out["op_id"] = op_id
        if settled == COMPLETED_BY_OTHER_OWNER:
            out["completed_by_other_owner"] = True
        return out

    @staticmethod
    def _drop_reverse_proposal(survivor_uuid: str, absorbed_uuid: str) -> None:
        """Drop a proposal recorded in the REVERSE direction (node_uuid = survivor, source_uuid =
        absorbed), but only when it still names THIS pair, so a row that has since been re-keyed to
        a different survivor is left alone. A cleanup failure must never abort a merge."""
        try:
            from menhir.infrastructure.pending_actions import PendingActionStore

            PendingActionStore().complete_if_source(
                survivor_uuid, amp.MERGE_PROPOSAL, absorbed_uuid
            )
        except Exception:
            logger.warning(
                "merge %s <- %s: could not drop the reverse-direction proposal",
                survivor_uuid, absorbed_uuid, exc_info=True,
            )

    def _adjudicate_abstention(
        self,
        request: dict[str, Any],
        result: dict[str, Any],
        *,
        expected_before: str | None,
        expected_after: str | None,
        owner_token: str,
    ) -> dict[str, Any]:
        """Adjudicate a repository abstention: prove the graph is untouched, or quarantine.

        The repository abstained at its own gate -- e.g. a node became COMPRESSED between PREPARE
        and MUTATE, so the in-mutation WHERE failed closed. Do NOT take that claim on trust: re-read
        the graph and prove it is untouched before declaring the op harmless.
        """
        op_id = str(request["op_id"])
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])
        reason = str(result.get("reason") or "REPOSITORY_ABSTAINED")
        post = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        post_fp = merge_state_fingerprint(post, op_id=op_id)
        if (
            expected_after and post_fp == expected_after
            # The fingerprint ignores the survivor's op stamp, so it cannot tell WHICH merge
            # absorbed the node. Requiring this op's stamp fails closed: a later merge into the
            # survivor (possible once another owner committed and released the fence) leaves
            # a real success quarantined for review, never a foreign absorption reported as ours.
            and post.get("last_merge_op_id") == op_id
        ):
            # Another owner already applied this very op, so this writer did no graph work.
            settled = commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed=f"repository abstained ({reason}); graph already at after-state={post_fp}",
            )
            if settled == COMPLETED_BY_OTHER_OWNER:
                return {"merged": 1, "op_id": op_id, "completed_by_other_owner": True}
            return {"merged": 1, "replayed": True, "op_id": op_id}
        fenced = result.get("fence_reason")
        if (
            post_fp == expected_before
            # The write admission refused, or an erase ran and removed what the merge needed:
            # nothing was written either way.
            or fenced
            or (
                post.get("survivor_present")
                and not post.get("lineage_recorded")
                and epoch_moved(self.graph_adapter, request, survivor_uuid)
            )
        ):
            # FAILED is terminal and RELEASES the pair fence -- quarantining here would lock the
            # pair out forever over a benign, non-destructive abstention, and would keep an
            # erase of either node unfinished.
            self.journal.mark_failed(
                op_id,
                reason=f"repository abstained: {reason}" + (f" ({fenced})" if fenced else ""),
                owner_token=owner_token,
            )
            return {"merged": 0, "reason": reason, "op_id": op_id}
        # It claimed to abstain but the graph moved: that is exactly the ambiguity NEEDS_REVIEW
        # exists for.
        self.journal.mark_needs_review(
            op_id,
            observed_error=(
                f"repository abstained ({reason}) but the graph is not at the expected "
                f"before-state: observed={post_fp} expected_before={expected_before} state={post}"
            ),
            owner_token=owner_token,
        )
        raise MergeDrift(
            f"merge {survivor_uuid} <- {absorbed_uuid} (op {op_id}): repository abstained but "
            "the graph changed; quarantined"
        )

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self, *, limit: int = 500, dry_run: bool = True) -> dict[str, Any]:
        """Classify the PREPARED backlog for this saga kind. Observation only.

        Live replay is NOT available here. A per-coordinator sweep cannot acquire the global
        PREPARE gate, cannot establish that a row's original writer is gone, and cannot atomically
        claim an abandoned row before touching the graph -- so replaying from here would mutate
        rows another process may still be executing. There is exactly one live replay authority,
        and it is the central dispatcher.

        The heartbeat that ``_apply`` opens does not close that hole either: it renews on an
        interval, so a reconciler acting on somebody else's row would dispatch its first mutation
        before the first renewal discovered the row was never its to claim.

        ``dry_run`` now defaults to True. Passing False raises rather than silently observing, so a
        caller cannot believe recovery ran.
        """
        if not dry_run:
            raise NotImplementedError(
                "per-coordinator live reconciliation is disabled: recovery must go through the "
                "central dispatcher, which holds the reconciliation gate, checks operation "
                "ownership, and claims an abandoned row before mutating. Use reconcile() to "
                "classify, or _replay_prepared() from an authority that already owns the rows."
            )
        return self._reconcile_sweep(limit=limit, dry_run=True)

    def _replay_prepared(self, *, limit: int = 500) -> dict[str, Any]:
        """The live replay sweep. Callable ONLY by an authority that already owns the rows.

        Private and unreachable through reconcile(). A caller must have taken the reconciliation
        gate, established that each row's original writer is gone, and claimed the row -- none of
        which this method does or can check for itself.

        It exists under a separate name rather than being deleted because it is the saga's only
        executable replay implementation, and the crash-recovery invariants it satisfies still have
        to be provable: a PREPARED row replays exactly once, drift quarantines without mutating, a
        missing precondition fails closed. Deleting it would have removed that evidence along with
        the unsafe entry point.
        """
        return self._reconcile_sweep(limit=limit, dry_run=False)

    def replay_prepared_row(
        self, row: Mapping[str, Any], *, owner_token: str
    ) -> tuple[str, dict[str, Any]]:
        """Replay ONE PREPARED row. The live counterpart to :meth:`classify_prepared_row`.

        Extracted so the central dispatcher can replay a row it has just CLAIMED. A whole-backlog
        sweep structurally cannot serve that purpose: ownership is a property of an individual row,
        and the claim that authorises a mutation has to immediately precede that mutation. A sweep
        would replay rows it never claimed.

        **The caller must already hold the right to touch this row.** Ownership is deliberately NOT
        re-checked here: the only place that check is sound is inside the claim transaction, which
        the caller holds and this method does not. Re-checking here would read as a safety net while
        actually being a race -- the row could be claimed by someone else between the two reads.

        Returns ``(outcome, diagnostics)`` from the live vocabulary. FAILED leaves the row PREPARED
        for a later pass rather than quarantining it, so a transient Neo4j outage does not become a
        permanent operator ticket; DRIFTED has already been quarantined by ``_apply``.
        """
        op_id = str(row["op_id"])
        if row.get("operation_kind") != "ENTITY_MERGE":
            return SKIPPED, {}
        try:
            request = json.loads(row["request_json"])
        except (TypeError, ValueError):
            self.journal.mark_needs_review(
                op_id,
                observed_error="unparseable request_json",
                owner_token=owner_token,
            )
            return DRIFTED, {"observed_error": "unparseable request_json"}
        try:
            result = self._apply(request, owner_token=owner_token)
            if result.get("completed_by_other_owner"):
                # The row moved under this claim (#404 F-4): not a clean replay.
                return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
            reason = result.get("reason")
            if reason in (MERGE_REFUSED_BY_FENCE, MERGE_ERASED_SINCE_PREPARE):
                return CLOSED_UNAPPLIED, {"observed_error": reason}
            return REPLAYED, {}
        except StaleTransitionError as exc:
            logger.warning("merge saga: op %s moved under the replay (stale): %s", op_id, exc)
            return STALE, {"observed_error": f"stale transition: {exc}", "stale": True}
        except MergeDrift as exc:
            logger.warning("merge saga: op %s drifted; left NEEDS_REVIEW", op_id)
            return DRIFTED, {"observed_error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- reported per row; one bad row must not abort
            logger.warning("merge saga: replay of op %s failed: %s", op_id, exc)
            return FAILED, {"observed_error": f"{type(exc).__name__}: {exc}"}

    def _reconcile_sweep(self, *, limit: int = 500, dry_run: bool = False) -> dict[str, Any]:
        """Replay every ENTITY_MERGE left PREPARED by a crash. Drift is reported, never repaired.

        When ``dry_run=True``, classify each row but mutate NOTHING: the counters forecast what a
        live replay would do, and ``outcomes`` records each row's decision (SKIP for non-ENTITY_MERGE
        kinds, WOULD_NEEDS_REVIEW for an unparseable request).
        """
        replayed = 0
        drifted = 0
        failed = 0
        closed = 0
        scanned = 0
        outcomes: list[dict[str, Any]] = []
        for row in self.journal.list_by_state("PREPARED", limit=limit):
            scanned += 1
            op_id = str(row["op_id"])
            operation_kind = row.get("operation_kind")
            if dry_run:
                outcome, diag = self.classify_prepared_row(row)
                entry: dict[str, Any] = {
                    "op_id": op_id,
                    "operation_kind": operation_kind,
                    "outcome": outcome,
                }
                if "observed_error" in diag:
                    entry["observed_error"] = diag["observed_error"]
                outcomes.append(entry)
                continue
            # The sweep is callable only by an authority that already owns the rows, so it acts as the row's owner.
            outcome = self.replay_prepared_row(
                row, owner_token=str(row.get("owner_token") or oo.process_owner_token())
            )[0]
            if outcome == REPLAYED:
                replayed += 1
            elif outcome == DRIFTED:
                drifted += 1
            elif outcome == FAILED:
                failed += 1
            elif outcome == CLOSED_UNAPPLIED:
                closed += 1
        result: dict[str, Any] = {"replayed": replayed, "drifted": drifted, "failed": failed}
        if closed:
            result["closed_unapplied"] = closed
        if dry_run:
            # replayed/drifted/failed stay 0 in dry-run: they count actions PERFORMED, and a
            # dry-run performs none. The forecast lives in counts/outcomes instead.
            result["dry_run"] = True
            result["scanned"] = scanned
            result["counts"] = summarize_outcomes(outcomes)
            result["outcomes"] = outcomes
        return result

    # ------------------------------------------------------------------ recovery reads
    def load_snapshot(self, op_id: str) -> dict[str, Any]:
        """Load and VALIDATE the recovery snapshot for a merge (version + checksum). Phase 5 (exact
        unmerge) consumes this; exposed here so the snapshot's durability is testable now."""
        row = self.journal.get(op_id)
        if row is None:
            raise MergeDrift(f"no operation {op_id!r}")
        raw = row.get("before_snapshot_json")
        if not raw:
            raise ms.SnapshotSchemaError(f"operation {op_id!r} has no recovery snapshot")
        return ms.load_snapshot(ms.loads(raw))


__all__ = [
    "APPROVAL_SUPERSEDED",
    "DECISION_STORE_UNAVAILABLE",
    "MergeCoordinator",
    "MergeDrift",
    "MERGE_SNAPSHOT_TOO_LARGE",
    "merge_state_fingerprint",
    "pair_key",
    "me",
]
