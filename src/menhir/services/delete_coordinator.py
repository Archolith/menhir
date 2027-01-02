"""Journaled physical-delete coordinators (plan Phase 6): ENTITY_DELETE, SESSION_TTL_DELETE, DECAY_DELETE.

Every delete path was destructive with no durable before-record:

* an explicit operator delete ran a bare DETACH DELETE -- once gone, gone;
* the session TTL sweep recorded its audit BEFORE deleting, from the CANDIDATE list. Its delete then
  re-filtered on ``scope = 'SESSION'``, so a node promoted in the race window was NOT deleted -- yet
  the audit already claimed it was. It logged its intent and called that a record;
* the decay sweep's bridge-and-delete re-checked almost nothing and left no record.

The missing durable-before-delete record is exactly why ~24 nodes destroyed by the degree-zero orphan
cleanup on 2026-07-12 were unrecoverable. All three kinds now journal a COMPLETE snapshot as PREPARED
before anything is destroyed, take the exact deleted-uuid list FROM THE MUTATION, and verify absence
before COMMITTED. The audit records what happened, not what was intended.

Evidence that becomes unreferenced is REPORTED, never deleted. Isolation is not authorization --
that inference is what caused the incident above.
"""

from __future__ import annotations

import json
import logging
import uuid as uuidlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from menhir.domain import merge_snapshot as ms
from menhir.domain.memory_types import get_policy
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.departed_subjects import departures_from_snapshot_node
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_watermark import ErasedSubjectPrepareError
from menhir.services import auto_mutation_policy as amp
from menhir.services.merge_coordinator import _canonical
from menhir.services.saga_writer_heartbeat import owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    close_after_failed_mutation,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    FAILED,
    REPLAYED,
    SKIP,
    SKIPPED,
    STALE,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    summarize_outcomes,
)
from menhir.clock import utc_now_iso as _utc_now_iso

logger = logging.getLogger(__name__)

NOTHING_TO_DELETE = "NOTHING_TO_DELETE"
PREPARE_FAILED = "PREPARE_FAILED"
SNAPSHOT_FAILED = "SNAPSHOT_FAILED"
POLICY_DECLINED = "POLICY_DECLINED"
MISSING_READ_VALUES = "MISSING_READ_VALUES"
GATE_REFUSED = "GATE_REFUSED"
ERASE_COVERS_TARGETS = "erase_covers_targets"
DELETE_FAILED = "DELETE_FAILED"


def _relationship_fingerprint(state: Mapping[str, Any]) -> tuple[int, list[str]]:
    """Incident-relationship count and the ``type|direction|peer`` signature multiset of a snapshot.

    The decay delete statement recomputes both under the node lock and refuses on a difference, so
    the journaled snapshot still describes exactly what is destroyed. Duplicates are kept: parallel
    edges to one peer are separate relationships, and a swap of one for an edge to a new peer must
    change the fingerprint.
    """
    rels = list(state.get("relationships") or [])
    sigs = sorted(
        f"{r['type']}|{r['direction']}|{r.get('peer_identity')}" for r in rels
    )
    return len(rels), sigs


def _merged_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Union per-target results into one result of the same shape.

    A reason survives only when every target carried it, so a partly deleted batch claims nothing.
    """
    merged: dict[str, Any] = {
        "deleted": sorted({u for r in results for u in r.get("deleted") or []}),
        "skipped": sorted({u for r in results for u in r.get("skipped") or []}),
        "already_absent": sorted({u for r in results for u in r.get("already_absent") or []}),
        "newly_unreferenced_evidence": sorted(
            {u for r in results for u in r.get("newly_unreferenced_evidence") or []}
        ),
    }
    op_ids = [str(r["op_id"]) for r in results if r.get("op_id")]
    if op_ids:
        merged["op_ids"] = op_ids
    reasons = [str(r["reason"]) for r in results if r.get("reason")]
    if len(reasons) == len(results) and len(set(reasons)) == 1:
        merged["reason"] = reasons[0]
    return merged


class DeleteDrift(RuntimeError):
    """The graph did not reach the expected after-state (targets still present)."""


@dataclass
class DeleteCoordinator:
    """The sanctioned entry point for physical deletion of Entity nodes."""

    graph_adapter: Any
    journal: GraphOperationsJournal

    def __post_init__(self) -> None:
        self.journal._ensure_ready()

    # ------------------------------------------------------------------ explicit operator delete
    def delete_entity(self, node_uuid: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Explicit operator delete of ONE Entity, with a complete durable snapshot first.

        This remains intentionally destructive -- the plan does not add a public undelete -- but the
        snapshot is retained so the deletion is auditable and, if a recovery tool is ever built, the
        node is not gone beyond reconstruction.
        """
        return self._run(
            kind="ENTITY_DELETE",
            targets=[node_uuid],
            require_scope=None,
            trigger="operator_delete",
            dry_run=dry_run,
        )

    # ------------------------------------------------------------------ session TTL sweep
    def delete_expired_session_nodes(
        self, *, session_id: str | None = None, dry_run: bool = False,
        exclude: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Delete SESSION nodes whose demotion TTL has expired.

        The scope filter stays on the mutation (a node promoted in the race window must survive), but
        the audit is now taken from the mutation's RETURN, so a target that escaped deletion is
        recorded as ``skipped``, never as deleted.

        Gated by MENHIR_AUTO_DELETE_MODE. "off" deletes nothing and reads nothing; "propose"
        records a pending proposal per expired node and deletes nothing; "on" deletes. NOTE: "on"
        has NO LLM approval yet -- expiry alone authorizes the delete. An explicit ``dry_run=True``
        keeps its normal dry-run result in every mode. ``exclude`` names nodes the caller could not
        finish checking this pass (#938); they are left for the next pass.
        """
        mode = amp.auto_delete_mode()
        if mode == "off" and not dry_run:
            return {"deleted": [], "skipped": [], "reason": amp.AUTO_DELETE_OFF}
        expired = self.graph_adapter.fetch_ttl_expired_session_uuids(session_id)
        targets = [str(r.get("uuid")) for r in (expired or [])
                   if r.get("uuid") and str(r.get("uuid")) not in exclude]
        if not targets:
            return {"deleted": [], "skipped": [], "reason": NOTHING_TO_DELETE}
        if mode == "propose" and not dry_run:
            amp.record_proposals(amp.DELETE_PROPOSAL, [
                (t, None, amp.proposal_context(amp.AUTO_DELETE_PROPOSED, "demote_ttl_expiry"))
                for t in targets
            ])
            logger.info("auto delete: proposed %d TTL-expired node(s), none deleted", len(targets))
            return {"deleted": [], "skipped": [], "would_delete": targets,
                    "reason": amp.AUTO_DELETE_PROPOSED}
        result = self._run(
            kind="SESSION_TTL_DELETE",
            targets=targets,
            require_scope="SESSION",
            trigger="demote_ttl_expiry",
            dry_run=dry_run,
        )
        if result.get("reason") != ERASE_COVERS_TARGETS or len(result.get("skipped") or []) <= 1:
            return result
        # One covered item must not stop the sweep's other items; each is tried once alone.
        alone: list[dict[str, Any]] = []
        for uuid in result["skipped"]:
            try:
                alone.append(self._run(
                    kind="SESSION_TTL_DELETE",
                    targets=[uuid],
                    require_scope="SESSION",
                    trigger="demote_ttl_expiry",
                    dry_run=dry_run,
                ))
            except Exception as exc:  # noqa: BLE001 - the journal keeps what the item got to
                logger.warning("SESSION_TTL_DELETE failed for %s: %s", uuid, type(exc).__name__)
                alone.append({"deleted": [], "skipped": [uuid], "reason": DELETE_FAILED})
        merged = _merged_results(alone)
        merged["already_absent"] = sorted(
            set(result.get("already_absent") or []) | set(merged["already_absent"])
        )
        return merged

    # ------------------------------------------------------------------ decay delete
    def delete_decayed_node(
        self,
        node_uuid: str,
        *,
        candidate: Mapping[str, Any],
        min_days: float,
        max_edge_count: int,
        max_sharpness: float,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete ONE COMPRESSED node the decay sweep selected, journaled, bridging its neighbours.

        The caller owns the ``auto_delete_mode`` gate. ``candidate`` is the row the selection read.
        Its type's policy (per-type thresholds, TEMPORAL ``target_date``) is applied here in Python
        before PREPARE, which is sound because the type, edge count, sharpness and recency it read
        are bound into the one mutation statement: that statement re-checks them (and the incident
        relationship set) on the live node under its lock, so a node rehydrated, recalled, retyped
        or re-linked after selection is skipped, not deleted. The result carries ``edges_bridged``
        and ``bridge_skipped_hubs`` from that statement; a decline carries a ``reason``.
        """
        read_type = str(candidate.get("type") or "SEMANTIC")
        policy = get_policy(read_type)
        if not policy.should_delete(dict(candidate)):
            return {"deleted": [], "skipped": [node_uuid], "reason": POLICY_DECLINED}
        recency = candidate.get("recency")
        if recency is None or candidate.get("sharpness") is None:
            return {"deleted": [], "skipped": [node_uuid], "reason": MISSING_READ_VALUES}
        return self._run(
            kind="DECAY_DELETE",
            targets=[node_uuid],
            require_scope=None,
            trigger="decay_sweep",
            dry_run=dry_run,
            decay_gate={
                "min_days": min_days,
                "max_edge_count": max_edge_count,
                "max_sharpness": max_sharpness,
                "read_type": read_type,
                "read_edge_count": int(candidate.get("edge_count") or 0),
                "read_sharpness": float(candidate["sharpness"]),
                "read_recency": str(recency),
                "requires_target_date": bool(policy.uses_target_date),
            },
        )

    # ------------------------------------------------------------------ the saga
    def _run(
        self,
        *,
        kind: str,
        targets: list[str],
        require_scope: str | None,
        trigger: str,
        dry_run: bool,
        decay_gate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        targets = [t for t in dict.fromkeys(targets) if t]
        if not targets:
            return {"deleted": [], "skipped": [], "reason": NOTHING_TO_DELETE}

        # Read BEFORE anything is captured: an erase that starts after this read is caught at PREPARE
        # instead of being journaled after its purge already ran.
        try:
            watermark = self.journal.read_erasure_watermark()
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s abstained: erase history unreadable: %s", kind, type(exc).__name__)
            return {"deleted": [], "skipped": targets, "reason": PREPARE_FAILED,
                    "diagnostics": {"error": type(exc).__name__}}
        # Complete before-snapshot of every target. Reuses the Phase 4 lossless capture, so a deleted
        # node's labels, typed properties, and full incident graph are all preserved.
        try:
            snapshots = {}
            for uuid in targets:
                state = self.graph_adapter.capture_node_state(uuid)
                if state is not None:
                    snapshots[uuid] = state
        except ms.SnapshotSchemaError as exc:
            return {"deleted": [], "skipped": targets, "reason": SNAPSHOT_FAILED,
                    "diagnostics": {"error": str(exc)}}

        present = sorted(snapshots)
        already_absent = sorted(set(targets) - set(present))
        if not present:
            # Every target is already gone: nothing to destroy, nothing to journal.
            return {"deleted": [], "skipped": [], "already_absent": already_absent,
                    "reason": NOTHING_TO_DELETE}

        # Evidence that these deletions would leave unreferenced. Reported, NOT deleted.
        orphan_evidence = self.graph_adapter.newly_unreferenced_evidence(present)

        fingerprint: dict[str, Any] | None = None
        if decay_gate is not None:
            count, signatures = _relationship_fingerprint(snapshots[present[0]])
            fingerprint = {"read_rel_count": count, "read_rel_signatures": signatures}

        if dry_run:
            if fingerprint is not None and not self.graph_adapter.decay_delete_gate_passes(
                present[0], **decay_gate, **fingerprint
            ):
                return {
                    "deleted": [], "skipped": present, "dry_run": True, "would_delete": [],
                    "reason": GATE_REFUSED, "already_absent": already_absent,
                    "newly_unreferenced_evidence": orphan_evidence,
                }
            return {
                "deleted": [], "skipped": [], "dry_run": True,
                "would_delete": present,
                "already_absent": already_absent,
                "newly_unreferenced_evidence": orphan_evidence,
            }

        op_id = uuidlib.uuid4().hex
        request = {
            "op_id": op_id,
            "kind": kind,
            "trigger": trigger,
            "targets": present,
            "require_scope": require_scope,
            "requested_at": _utc_now_iso(),
        }
        if decay_gate is not None and fingerprint is not None:
            request["decay_gate"] = decay_gate
            request["relationship_count"] = fingerprint["read_rel_count"]
        snapshot_payload = {
            "schema_version": ms.SCHEMA_VERSION,
            "nodes": snapshots,
            "newly_unreferenced_evidence": orphan_evidence,
        }

        # PREPARED -- durable before anything is destroyed (invariant 3). If this fails, nothing is
        # deleted: a delete may only proceed once its recovery record exists.
        # `snapshots` is also where each item's namespace comes from (#895): the journal row has
        # no namespace and the node is gone by the time an erase would need it.
        token = oo.new_claim_token()
        try:
            departures = [
                departure
                for uuid in present
                for departure in departures_from_snapshot_node(snapshots[uuid])
            ]
            snapshot_json = ms.dumps(snapshot_payload, enforce_size_limit=False)
            self.journal.prepare(
                operation_kind=kind,
                request_json=_canonical(request),
                target_uuid=present[0] if len(present) == 1 else None,
                target_key=None,  # a delete batch is not a single fenceable key
                before_snapshot_json=snapshot_json,
                op_id=op_id,
                owner_token=token,
                erasure_watermark=watermark,
                departures=departures,
            )
        except ErasedSubjectPrepareError:
            # An erase covers a target: never journal text the erase may have purged.
            logger.info("%s skipped %s: an erase covers it", kind, present)
            return {"deleted": [], "skipped": present, "already_absent": already_absent,
                    "reason": ERASE_COVERS_TARGETS}
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s abstained: PREPARE failed: %s", kind, exc)
            return {"deleted": [], "skipped": present, "reason": PREPARE_FAILED,
                    "diagnostics": {"error": str(exc)}}

        # Everything from here to the terminal journal transition runs under this process's
        # ownership heartbeat (CF-211 part 2), so a reconciler can tell "still deleting here" from
        # "crashed midway". Unlike the other three coordinators the mutation is inline rather than in
        # an _apply, so the scope is opened here -- immediately after PREPARE, which is the first
        # moment a claim exists to hold.
        with owned_mutation(self.journal, op_id, operation_kind=kind, owner_token=token):
            return self._mutate_and_verify(
                op_id=op_id, kind=kind, present=present, require_scope=require_scope,
                already_absent=already_absent, orphan_evidence=orphan_evidence,
                owner_token=token, decay_gate=decay_gate, fingerprint=fingerprint,
            )

    def _mutate_and_verify(
        self,
        *,
        op_id: str,
        kind: str,
        present: list[str],
        require_scope: str | None,
        already_absent: list[str],
        orphan_evidence: list[str],
        owner_token: str,
        decay_gate: dict[str, Any] | None = None,
        fingerprint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Destroy, verify absence, then transition. Runs inside the ownership heartbeat scope."""
        # MUTATE -- the exact deleted set comes back FROM the mutation, not from our intent.
        bridge_outcome: dict[str, Any] = {}
        try:
            if kind == "DECAY_DELETE":
                # One statement: lock, re-check every delete predicate, bridge, DETACH DELETE.
                bridge_outcome = self.graph_adapter.bridge_and_delete(
                    present[0], **(decay_gate or {}), **(fingerprint or {})
                )
                deleted = list(present) if int(bridge_outcome.get("deleted", 0) or 0) else []
            else:
                # Only the TTL sweep re-checks expiry in the statement; ENTITY_DELETE is unchanged.
                ttl_kwargs = {"require_expired_ttl": True} if kind == "SESSION_TTL_DELETE" else {}
                deleted = self.graph_adapter.delete_entities_returning_uuids(
                    present,
                    require_scope=require_scope,
                    protect_retention=(kind == "SESSION_TTL_DELETE"),
                    **ttl_kwargs,
                )
        except Exception as exc:  # noqa: BLE001
            close_after_failed_mutation(
                self.journal, op_id, owner_token=owner_token, exc=exc,
                prove_before=lambda: all(
                    self.graph_adapter.capture_node_state(u) is not None for u in present
                ),
            )
            raise

        deleted = sorted(deleted)
        # A target that survived (e.g. promoted out of SESSION scope between the read and the write)
        # is CONFLICTED, not deleted. The old code would have logged it as deleted.
        skipped = sorted(set(present) - set(deleted))

        # VERIFY absence before COMMITTED. A target we believe we deleted must actually be gone.
        still_present = [u for u in deleted if self.graph_adapter.capture_node_state(u) is not None]
        if still_present:
            quarantine_after_graph_work(
                self.journal, op_id,
                observed_error=f"nodes reported deleted are still present: {still_present}",
                owner_token=owner_token,
            )
            raise DeleteDrift(f"{kind} (op {op_id}): {still_present} still present after delete")

        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=bool(deleted),
            observed=f"delete verified absent: {deleted}",
        )
        amp.complete_proposals(amp.DELETE_PROPOSAL, deleted)
        result: dict[str, Any] = {
            "op_id": op_id,
            "deleted": deleted,
            "skipped": skipped,          # requested, but not deleted (conflicted)
            "already_absent": already_absent,
            "newly_unreferenced_evidence": orphan_evidence,  # reported; never deleted
        }
        if kind == "DECAY_DELETE":
            result["edges_bridged"] = int(bridge_outcome.get("edges_bridged", 0) or 0)
            result["bridge_skipped_hubs"] = list(bridge_outcome.get("bridge_skipped_hubs") or [])
            result["bridge_uuids"] = list(bridge_outcome.get("bridge_uuids") or [])
            if result["bridge_uuids"]:
                # The journal has no commit payload; each bridge also carries bridged_from = target.
                logger.info("%s (op %s) created bridges %s", kind, op_id, result["bridge_uuids"])
            if not deleted:
                result["reason"] = bridge_outcome.get("reason") or GATE_REFUSED
        if settled == COMPLETED_BY_OTHER_OWNER:
            result["completed_by_other_owner"] = True
        return result

    # ------------------------------------------------------------------ recovery reads
    def load_snapshot(self, op_id: str) -> dict[str, Any]:
        """The complete before-snapshot of a delete. Survives the nodes it describes."""
        row = self.journal.get(op_id)
        if row is None or not row.get("before_snapshot_json"):
            raise ms.SnapshotSchemaError(f"operation {op_id!r} has no snapshot")
        return ms.loads(row["before_snapshot_json"])

    def classify_prepared_row(self, row: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """Classify ONE PREPARED journal row. Pure: performs no durable mutation.

        A delete left PREPARED by a crash is never replayed -- re-running it would destroy nodes
        that a crash spared. So this only OBSERVES whether the delete already happened: if every
        target is gone the delete completed (mark already applied); if any survive an operator
        decides (needs review).
        """
        operation_kind = row.get("operation_kind")
        if operation_kind not in ("ENTITY_DELETE", "SESSION_TTL_DELETE", "DECAY_DELETE"):
            return SKIP, {}
        # Structural problems with the ROW are classified; infrastructure failures are NOT.
        #
        # This method is the one seam used by BOTH the live sweep and the dry-run, so the catch here
        # has to be narrow. A broad `except Exception` would fold a transient graph outage into
        # WOULD_NEEDS_REVIEW, and in live mode that quarantines the row -- which fences its
        # participants and demands an operator -- when the correct outcome is to leave it PREPARED
        # and retry later. So capture_node_state below is deliberately OUTSIDE any handler. The
        # central dispatcher wraps handler calls broadly, which is what keeps an OBSERVE pass alive
        # without granting a live sweep permission to quarantine on an outage.
        try:
            request = json.loads(row["request_json"])
        except (TypeError, ValueError, KeyError):
            return WOULD_NEEDS_REVIEW, {"observed_error": "unparseable request_json"}
        try:
            targets = [str(t) for t in request.get("targets") or []]
        except (AttributeError, TypeError) as exc:
            return WOULD_NEEDS_REVIEW, {
                "observed_error": f"unclassifiable row: {type(exc).__name__}: {exc}"
            }
        survivors = [
            u for u in targets if self.graph_adapter.capture_node_state(u) is not None
        ]
        if survivors:
            # Stays NEEDS_REVIEW even for DECAY_DELETE: an owner whose heartbeat expired might still
            # commit its statement, so a surviving node is not proof that none will run.
            return WOULD_NEEDS_REVIEW, {
                "survivors": survivors,
                "observed_error": (
                    f"crash left the delete incomplete; still present: {survivors}. "
                    "NOT retried automatically -- deleting them now could destroy nodes the "
                    "crash spared."
                ),
            }
        return WOULD_MARK_ALREADY_APPLIED, {}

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
        """Resolve ONE PREPARED delete row. The live counterpart to :meth:`classify_prepared_row`.

        Nothing is ever re-executed here, and that is the point: re-running a delete would destroy
        nodes a crash spared. This only records the truth the graph already tells -- every target
        gone means the delete completed and the row commits; any survivor means an operator decides.
        REPLAYED therefore reports "reached a terminal state", not "mutated the graph".

        **The caller must already hold the right to touch this row.** Ownership is deliberately not
        re-checked here; the only sound place for that check is inside the claim transaction the
        caller holds.
        """
        op_id = str(row["op_id"])
        outcome, diagnostics = self.classify_prepared_row(row)
        if outcome == SKIP:
            return SKIPPED, {}
        if outcome == WOULD_MARK_ALREADY_APPLIED:
            if commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed="every delete target already absent",
            ) == COMPLETED_BY_OTHER_OWNER:
                return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
            return REPLAYED, {}
        if outcome == WOULD_NEEDS_REVIEW:
            observed = diagnostics["observed_error"]
            self.journal.mark_needs_review(
                op_id, observed_error=observed, owner_token=owner_token
            )
            diag: dict[str, Any] = {"observed_error": observed}
            if "survivors" in diagnostics:
                diag["survivors"] = diagnostics["survivors"]
            return DRIFTED, diag
        # A classification this coordinator does not emit. The sweep used to fall through silently;
        # surfacing it is what lets the dispatcher notice a contract break instead of a quiet no-op.
        return FAILED, {"observed_error": f"unhandled delete classification {outcome!r}"}

    def _reconcile_sweep(self, *, limit: int = 500, dry_run: bool = False) -> dict[str, Any]:
        """A delete left PREPARED by a crash: determine whether it happened, and record the truth.

        There is nothing to replay -- re-running a delete would destroy nodes that a crash spared. So
        this only OBSERVES: if every target is gone, the delete completed and the row commits; if any
        survive, an operator decides.

        ``dry_run`` performs every read exactly as live mode does but mutates nothing: no journal
        write of any kind. It adds ``scanned``, ``counts`` and the per-row ``outcomes``.
        """
        committed = 0
        review = 0
        scanned = 0
        outcomes: list[dict[str, Any]] = []
        for row in self.journal.list_by_state("PREPARED", limit=limit):
            scanned += 1
            op_id = str(row["op_id"])
            if dry_run:
                # Classified here rather than above the branch so each mode performs EXACTLY one
                # classification per row. classify_prepared_row reads graph state; running it in
                # both the forecast and the action path would double every read in live mode.
                outcome, diagnostics = self.classify_prepared_row(row)
                entry: dict[str, Any] = {
                    "op_id": op_id,
                    "operation_kind": row.get("operation_kind"),
                    "outcome": outcome,
                }
                if "observed_error" in diagnostics:
                    entry["observed_error"] = diagnostics["observed_error"]
                if "survivors" in diagnostics:
                    entry["survivors"] = diagnostics["survivors"]
                outcomes.append(entry)
                continue
            # The sweep is callable only by an authority that already owns the rows: it acts as the row's owner.
            live = self.replay_prepared_row(
                row, owner_token=str(row.get("owner_token") or oo.process_owner_token())
            )[0]
            if live == REPLAYED:
                committed += 1
            elif live == DRIFTED:
                review += 1
        if dry_run:
            # committed/needs_review stay 0: they count journal transitions PERFORMED, and a
            # dry-run performs none. Reporting them as if they had happened is the same lie as
            # calling the happy path WOULD_COMMIT. The forecast lives in counts/outcomes.
            return {
                "committed": committed,
                "needs_review": review,
                "dry_run": True,
                "scanned": scanned,
                "counts": summarize_outcomes(outcomes),
                "outcomes": outcomes,
            }
        return {"committed": committed, "needs_review": review}


__all__ = ["DeleteCoordinator", "DeleteDrift", "NOTHING_TO_DELETE", "PREPARE_FAILED"]
