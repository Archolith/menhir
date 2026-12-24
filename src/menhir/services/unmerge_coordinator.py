"""UnmergeCoordinator -- the exact, replayable inverse of a journaled merge (plan Phase 5).

The legacy `scripts/unmerge.py` recreated the absorbed node, then restored relationships, then fixed
provenance -- in FIVE separate statements, guarded by "skip if the node already exists". A crash
after statement one left a bare node with no edges, and every rerun then SKIPPED it: permanently
half-restored, silently. It also could not reverse the survivor's delta at all ("no pre-merge
survivor snapshot exists"), and its snapshot was lossy.

This coordinator replaces it. It restores from the Phase 4 lossless snapshot in ONE atomic
transaction and refuses to run at all unless it can be exact:

    LOAD       the forward ENTITY_MERGE operation + its versioned, checksummed snapshot
    GUARD      the graph must still be in the merge's after-state, the survivor must still hold
               exactly what the merge wrote, and every snapshot peer must still exist
    PREPARED   journal the ENTITY_UNMERGE before touching the graph (invariant 3)
    MUTATE     one atomic restore
    VERIFY     the complete after-state; only an exact match may COMMIT (invariant 5)
    REVERSED   mark the forward merge reversed

Invariant 9 is the spine: an unmerge may restore only when the current graph matches the forward
merge's expected after-state. Newer or conflicting state is PRESERVED and routed to NEEDS_REVIEW --
we never overwrite something a human or a later job changed. A missing peer is likewise a refusal,
never a fabrication: the default is all-or-nothing.

Exact means content, provenance and links. Retention is not reversed: a merge may have raised the
survivor's scope and cleared its TTL, and the restore leaves both as they are (the survivor may have
been promoted since). The restored node's ``ttl_expires`` is cleared, so retention only ever rises.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid as uuidlib
from collections.abc import Mapping
from dataclasses import dataclass

from typing import Any, NoReturn

from menhir.domain import merge_delta as md
from menhir.domain import merge_snapshot as ms
from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_watermark import snapshot_subject_uuids
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.merge_coordinator import (
    MergeDrift,
    _canonical,
    merge_state_fingerprint,
    pair_key,
)
from menhir.services.saga_erasure_epoch import (
    EPOCH_KEY,
    ERASED_SINCE_PREPARE,
    REFUSED_BY_FENCE,
    stored_epoch,
)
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
    STALE,
    SKIPPED,
    WOULD_FAIL,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    WOULD_RESTORE,
    summarize_outcomes,
)
from menhir.services.split_unmerge_guard import (
    SPLIT_SINCE_MERGE,
    SplitBlock,
    find_split_blocking_unmerge,
    split_block_message,
)
from menhir.clock import utc_now_iso as _utc_now_iso

logger = logging.getLogger(__name__)

# Stable refusal reason codes (contract surface for operator tooling and tests).
NOT_A_COMMITTED_MERGE = "NOT_A_COMMITTED_MERGE"
NO_SNAPSHOT = "NO_SNAPSHOT"
SNAPSHOT_ERASED = "snapshot_erased"
GRAPH_NOT_IN_MERGE_AFTER_STATE = "GRAPH_NOT_IN_MERGE_AFTER_STATE"
SURVIVOR_CHANGED_SINCE_MERGE = "SURVIVOR_CHANGED_SINCE_MERGE"
MISSING_PEER = "MISSING_PEER"
PREPARE_FAILED = "PREPARE_FAILED"
ALREADY_RESTORED = "ALREADY_RESTORED"
UNMERGE_REFUSED_BY_ERASE = "UNMERGE_REFUSED_BY_ERASE"


def _plan_facts(plan: Mapping[str, Any]) -> list[tuple[str, str]]:
    """``(fact_uuid, peer_uuid)`` pairs the restore plan carries. Missing keys mean no facts."""
    facts: list[tuple[str, str]] = []
    for key in ("fact_out", "fact_in"):
        for item in plan.get(key) or []:
            facts.append((str(item["uuid"]), str(item["peer_uuid"])))
    return facts


def _plan_fact_uuids(plan: Mapping[str, Any]) -> list[str]:
    """Sorted distinct fact uuids of the restore plan's fact_out + fact_in (ids only)."""
    return sorted({uuid for uuid, _peer in _plan_facts(plan)})


def _split_refusal(
    block: SplitBlock,
    *,
    merge_op_id: str | None,
    op_id: str | None = None,
) -> dict[str, Any]:
    """The shared SPLIT_SINCE_MERGE refusal shape (with op_id once a row was prepared)."""
    diagnostics: dict[str, Any] = {
        "merge_op_id": merge_op_id,
        "split_op_id": block.split_op_id,
        "original_uuid": block.original_uuid,
        "rule": block.rule,
    }
    if op_id is not None:
        diagnostics["op_id"] = op_id
    return {
        "restored": 0,
        "reason": SPLIT_SINCE_MERGE,
        "message": split_block_message(block),
        "diagnostics": diagnostics,
    }


@dataclass
class UnmergeCoordinator:
    """The ONLY sanctioned exact-unmerge entry point."""

    graph_adapter: Any
    journal: GraphOperationsJournal

    def __post_init__(self) -> None:
        self.journal._ensure_ready()

    def _snapshot_was_erased(self, merge_op_id: str) -> bool:
        """Whether an erasure of any subject of this merge has purged content.

        True only when the op has a graph_operation_subjects row matching an erasure_subjects
        NODE_UUID row already stamped purged. Any read failure reads as False (NO_SNAPSHOT).
        """
        try:
            with connect_telemetry_db(self.journal.db_path) as conn:
                row = conn.execute(
                    "SELECT 1 FROM graph_operation_subjects s "
                    "JOIN erasure_subjects e ON e.subject_value = s.subject_uuid "
                    "WHERE s.op_id = ? AND e.subject_type = 'NODE_UUID' "
                    "AND e.purged_at IS NOT NULL LIMIT 1",
                    (merge_op_id,),
                ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _load_merge(
        self, merge_op_id: str
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """One read of the merge row: ``(refusal, raw snapshot, snapshot body)``."""
        merge_row = self.journal.get(merge_op_id)
        if (
            merge_row is None
            or merge_row.get("operation_kind") != "ENTITY_MERGE"
            or merge_row.get("state") != "COMMITTED"
        ):
            state = merge_row.get("state") if merge_row else None
            return {
                "restored": 0, "reason": NOT_A_COMMITTED_MERGE,
                "diagnostics": {"merge_op_id": merge_op_id, "state": state},
            }, "", {}

        raw = merge_row.get("before_snapshot_json")
        if raw == ERASED_MARKER or (not raw and self._snapshot_was_erased(merge_op_id)):
            return {
                "restored": 0, "reason": SNAPSHOT_ERASED,
                "message": (
                    "this merge is permanently non-reversible: an erasure removed its snapshot"
                ),
                "diagnostics": {"merge_op_id": merge_op_id},
            }, "", {}
        if not raw:
            return {"restored": 0, "reason": NO_SNAPSHOT,
                    "diagnostics": {"merge_op_id": merge_op_id}}, "", {}

        # Version + checksum are validated here; an unsupported or corrupt snapshot fails CLOSED
        # rather than being reinterpreted (plan section 2).
        return None, raw, ms.load_snapshot(ms.loads(raw))

    # ------------------------------------------------------------------ public API
    def unmerge(self, merge_op_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Reverse a COMMITTED ENTITY_MERGE exactly. Abstains rather than approximating.

        ``dry_run`` runs every guard and reports what WOULD be restored, without mutating.

        The snapshot the plan uses is read AFTER the survivor's erase epoch and the erasure
        watermark, so an erase that finishes later is caught by PREPARE or by the graph write.
        """
        refusal, _, body = self._load_merge(merge_op_id)
        if refusal is not None:
            return refusal
        current_epoch = self.graph_adapter.read_merge_copy_epoch(
            ms.decode_node(body["survivor"])["uuid"]
        )
        # -1 matches no epoch; a missing survivor is refused by the state guard below.
        read_epoch = -1 if current_epoch is None else current_epoch
        watermark = self.journal.read_erasure_watermark()
        refusal, raw, body = self._load_merge(merge_op_id)
        if refusal is not None:
            return refusal
        absorbed = ms.decode_node(body["absorbed"])
        survivor = ms.decode_node(body["survivor"])
        survivor_uuid, absorbed_uuid = survivor["uuid"], absorbed["uuid"]

        # --- GUARD 1: the graph must still be in the forward merge's after-state (invariant 9).
        observed = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        merged_fp = merge_state_fingerprint(
            {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True},
            op_id=merge_op_id,
        )
        restored_fp = merge_state_fingerprint(
            {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False},
            op_id=merge_op_id,
        )
        observed_fp = merge_state_fingerprint(observed, op_id=merge_op_id)

        if observed_fp == restored_fp:
            # Already inverted (e.g. a crash after the restore but before COMMITTED). Idempotent.
            return {"restored": 0, "reason": ALREADY_RESTORED,
                    "diagnostics": {"merge_op_id": merge_op_id}}
        if observed_fp != merged_fp:
            return {
                "restored": 0, "reason": GRAPH_NOT_IN_MERGE_AFTER_STATE,
                "diagnostics": {"observed": observed, "merge_op_id": merge_op_id},
            }

        # --- Build the restore plan early: the split guard below inspects its moved facts, and
        # the fingerprint checks above must still win first.
        plan = self._build_restore_plan(survivor, absorbed)

        # --- SPLIT GUARD (Unit 4a): a standing split since this merge would make the restore
        # recreate a fact the split moved. Refuses before GUARD 2 and before any journal write.
        conflict = find_split_blocking_unmerge(
            self.journal,
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            facts=_plan_facts(plan),
            merge_op_id=merge_op_id,
        )
        if conflict is not None:
            return _split_refusal(conflict, merge_op_id=merge_op_id)

        # --- GUARD 2: the survivor must still hold exactly what the merge wrote. If someone changed
        # it afterwards, that newer state is PRESERVED, not clobbered (invariant 9).
        current_survivor = self.graph_adapter.fetch_survivor_properties(survivor_uuid) or {}
        matches, differences = md.survivor_matches_merge_output(
            current_survivor, survivor["properties"], absorbed["properties"]
        )
        if not matches:
            return {
                "restored": 0, "reason": SURVIVOR_CHANGED_SINCE_MERGE,
                "diagnostics": {"differences": differences, "merge_op_id": merge_op_id},
            }

        # --- GUARD 3: every peer the snapshot references must still exist. We do not fabricate a
        # peer, and we do not silently drop the edge -- the default is all-or-nothing.
        rels = absorbed["relationships"]
        peer_uuids = [r["peer_uuid"] for r in rels if r.get("peer_uuid")]
        unidentified = [r for r in rels if not r.get("peer_uuid")]
        present = self.graph_adapter.peers_exist(peer_uuids)
        missing = sorted({u for u in peer_uuids if u not in present})
        if missing or unidentified:
            return {
                "restored": 0, "reason": MISSING_PEER,
                "diagnostics": {
                    "missing_peers": missing,
                    "peers_without_uuid": [
                        r.get("peer_identity") for r in unidentified
                    ],
                    "merge_op_id": merge_op_id,
                },
            }

        if dry_run:
            return self._dry_run_report(
                merge_op_id, read_epoch, raw, survivor_uuid, absorbed, plan
            )

        op_id = uuidlib.uuid4().hex
        request = {
            "op_id": op_id,
            "merge_op_id": merge_op_id,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "requested_at": _utc_now_iso(),
            "expected_before_sha256": merged_fp,
            "fact_uuids": _plan_fact_uuids(plan),
            EPOCH_KEY: read_epoch,
        }

        # --- PREPARED before any mutation (invariant 3). The forward merge is COMMITTED, so its pair
        # fence is released; this row re-fences the same pair for the duration of the unmerge.
        token = oo.new_claim_token()
        try:
            self.journal.prepare(
                operation_kind="ENTITY_UNMERGE",
                request_json=_canonical(request),
                target_uuid=absorbed_uuid,
                target_key=pair_key(survivor_uuid, absorbed_uuid),
                before_snapshot_json=raw,  # carry the same snapshot, so this row is self-contained
                expected_after_sha256=restored_fp,
                reverses_op_id=merge_op_id,
                erasure_watermark=watermark,
                op_id=op_id,
                owner_token=token,
            )
        except Exception as exc:  # noqa: BLE001
            return {"restored": 0, "reason": PREPARE_FAILED, "diagnostics": {"error": str(exc)}}

        return self._apply(request, plan, owner_token=token)

    def _dry_run_report(
        self,
        merge_op_id: str,
        read_epoch: int,
        snapshot_json: str,
        survivor_uuid: str,
        absorbed: dict[str, Any],
        plan: dict[str, Any],
    ) -> dict[str, Any]:
        """What a live undo would restore, or the refusal it would get from the erase fence."""
        absorbed_uuid = absorbed["uuid"]
        fence_reason = self.graph_adapter.undo_copy_refusal(
            survivor_uuid,
            read_epoch=read_epoch,
            anchor_uuids=snapshot_subject_uuids(
                {"survivor_uuid": survivor_uuid, "absorbed_uuid": absorbed_uuid}, snapshot_json
            ),
        )
        if fence_reason is not None:
            return {
                "restored": 0, "reason": UNMERGE_REFUSED_BY_ERASE,
                "diagnostics": {"fence_reason": fence_reason, "merge_op_id": merge_op_id},
            }
        return {
            "restored": 0, "reason": "DRY_RUN",
            "would_restore": {
                "absorbed_uuid": absorbed_uuid,
                "labels": absorbed["labels"],
                "properties": len(plan["absorbed_properties"]),
                "out_relationships": len(plan["out_rels"]) + len(plan["fact_out"]),
                "in_relationships": len(plan["in_rels"]) + len(plan["fact_in"]),
                "fact_relationships": len(plan["fact_out"]) + len(plan["fact_in"]),
                "rebound_episodes_to_remove": plan["rebound_episodes"],
                "rebound_retention_sources_to_remove": plan["rebound_retention_sources"],
                "survivor_properties_restored": plan["survivor_properties"],
            },
        }

    # ------------------------------------------------------------------ saga body
    def _build_restore_plan(
        self, survivor: dict[str, Any], absorbed: dict[str, Any]
    ) -> dict[str, Any]:
        """Turn the decoded snapshot into the exact parameters of the atomic restore."""
        rels = absorbed["relationships"]
        survivor_uuid, absorbed_uuid = (
            n.get("uuid") or (n.get("properties") or {}).get("uuid") for n in (survivor, absorbed)
        )

        def _moved_fact(r: dict[str, Any]) -> bool:
            # The same predicate merge_entity moves by, so these are exactly the moved edges.
            return ms.is_moved_fact(r, survivor_uuid=survivor_uuid, absorbed_uuid=absorbed_uuid)

        def _facts(direction: str) -> list[dict[str, Any]]:
            # One entry per (uuid, peer): the restore moves back EVERY survivor copy of it, so a
            # repeated entry would restore parallel duplicates twice.
            seen: dict[tuple[str, str], dict[str, Any]] = {}
            for r in rels:
                if r["direction"] == direction and _moved_fact(r):
                    key = (r["properties"]["uuid"], r["peer_uuid"])
                    seen.setdefault(key, {
                        "uuid": r["properties"]["uuid"],
                        "peer_uuid": r["peer_uuid"],
                        "properties": r["properties"],
                    })
            return list(seen.values())

        out_rels = [
            {"type": r["type"], "peer_uuid": r["peer_uuid"], "properties": r["properties"]}
            for r in rels if r["direction"] == "out" and not _moved_fact(r)
        ]
        in_rels = [
            {"type": r["type"], "peer_uuid": r["peer_uuid"], "properties": r["properties"]}
            for r in rels if r["direction"] == "in" and not _moved_fact(r)
        ]
        fact_out = _facts("out")
        fact_in = _facts("in")

        # The MENTIONS the merge REBOUND onto the survivor = the absorbed node's mentioning episodes
        # MINUS the ones the survivor already had. Removing all of them would strip provenance the
        # survivor legitimately owned; removing none would leave an episode mentioning BOTH identities
        # (fabricated provenance that would then trip the co-mention veto).
        absorbed_eps = {
            r["peer_uuid"] for r in rels
            if r["type"] == "MENTIONS" and r["direction"] == "in" and r.get("peer_uuid")
        }
        survivor_eps = {
            r["peer_uuid"] for r in survivor["relationships"]
            if r["type"] == "MENTIONS" and r["direction"] == "in" and r.get("peer_uuid")
        }
        rebound = sorted(absorbed_eps - survivor_eps)
        drops = self._mention_surface_drops(
            rels, survivor["relationships"], absorbed_eps & survivor_eps
        )
        absorbed_retention_sources = {
            r["peer_uuid"] for r in rels
            if r["type"] == "RETENTION_SOURCE"
            and r["direction"] == "in"
            and r.get("peer_uuid")
        }
        survivor_retention_sources = {
            r["peer_uuid"] for r in survivor["relationships"]
            if r["type"] == "RETENTION_SOURCE"
            and r["direction"] == "in"
            and r.get("peer_uuid")
        }
        rebound_retention_sources = sorted(
            absorbed_retention_sources - survivor_retention_sources
        )

        return {
            "absorbed_labels": absorbed["labels"],
            "absorbed_properties": ms.restorable_properties(absorbed["properties"]),
            "out_rels": out_rels,
            "in_rels": in_rels,
            "survivor_properties": md.restorable_survivor_properties(survivor["properties"]),
            "rebound_episodes": rebound,
            "mention_surface_drops": drops,
            "rebound_retention_sources": rebound_retention_sources,
            "fact_out": fact_out,
            "fact_in": fact_in,
        }

    def _mention_surface_drops(
        self,
        rels: list[dict[str, Any]],
        survivor_rels: list[dict[str, Any]],
        shared_episodes: set[str],
    ) -> list[dict[str, Any]]:
        """The MENTIONS surfaces to drop for episodes both identities already mentioned.

        For each shared episode, the absorbed node's surfaces MINUS the survivor's: the merge
        rebound the absorbed node's MENTIONS onto the survivor, so only the surfaces the survivor
        did not already own are fabricated provenance.
        """
        drops: list[dict[str, Any]] = []
        for ep in sorted(shared_episodes):
            absorbed_surfaces = self._mention_surfaces(rels, ep)
            survivor_surfaces = set(self._mention_surfaces(survivor_rels, ep))
            surfaces_to_drop = [s for s in absorbed_surfaces if s not in survivor_surfaces]
            if surfaces_to_drop:
                drops.append({"episode_uuid": ep, "surfaces": surfaces_to_drop})
        return drops

    def _mention_surfaces(
        self, rels: list[dict[str, Any]], episode_uuid: str
    ) -> list[Any]:
        """The MENTIONS surfaces recorded on ``rels`` for one episode, in first-seen order."""
        surfaces: list[Any] = []
        for r in rels:
            if (
                r["type"] == "MENTIONS"
                and r["direction"] == "in"
                and r.get("peer_uuid") == episode_uuid
            ):
                found = (r.get("properties") or {}).get("surfaces")
                if found is None:
                    continue
                for surface in found:
                    if surface not in surfaces:
                        surfaces.append(surface)
        return surfaces

    def _classify_replay(self, request: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Classify a PREPARED unmerge row WITHOUT mutating anything.

        Returns (outcome, diagnostics): exactly the pre-mutation decision that live replay would
        make, so a dry-run can report it without touching the journal or the graph. This method is
        PURE -- it must never call mark_committed / mark_needs_review / _mark_merge_reversed /
        record_attempt / restore_merge_snapshot.
        """
        op_id = str(request["op_id"])
        survivor_uuid = str(request["survivor_uuid"])
        absorbed_uuid = str(request["absorbed_uuid"])
        merge_op_id = str(request["merge_op_id"])
        row = self.journal.get(op_id) or {}
        expected_after = row.get("expected_after_sha256")
        expected_before = request.get("expected_before_sha256")

        # The refusal is read BEFORE the state: a seal moves the epoch under the same lock as the
        # write, so a state read after "epoch moved" includes any write that got in first.
        epoch = stored_epoch(request)
        refusal = self.graph_adapter.undo_copy_refusal(
            survivor_uuid,
            read_epoch=-1 if epoch is None else epoch,
            anchor_uuids=snapshot_subject_uuids(request, row.get("before_snapshot_json")),
        )
        observed = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        observed_fp = merge_state_fingerprint(observed, op_id=op_id)

        diagnostics = {
            "op_id": op_id,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "merge_op_id": merge_op_id,
            "observed_fp": observed_fp,
            "expected_before": expected_before,
            "expected_after": expected_after,
        }

        if expected_after and observed_fp == expected_after:
            return (WOULD_MARK_ALREADY_APPLIED, diagnostics)
        # Not applied, and an erase may have run since PREPARE: close the row unapplied rather
        # than quarantine it, which would keep the erase unfinished.
        if (
            observed.get("survivor_present")
            and observed.get("lineage_recorded")
            and refusal == "epoch_moved"
        ):
            diagnostics["observed_error"] = ERASED_SINCE_PREPARE
            diagnostics["fence_reason"] = refusal
            return (WOULD_FAIL, diagnostics)
        if expected_before is None:
            diagnostics["observed_error"] = (
                "request has no expected_before_sha256; cannot verify precondition"
            )
            return (WOULD_NEEDS_REVIEW, diagnostics)
        if observed_fp != expected_before:
            diagnostics["observed_error"] = (
                f"precondition drift: observed={observed_fp} "
                f"expected_before={expected_before} expected_after={expected_after}"
            )
            return (WOULD_NEEDS_REVIEW, diagnostics)
        if refusal is not None:
            diagnostics["observed_error"] = f"{REFUSED_BY_FENCE} ({refusal})"
            diagnostics["fence_reason"] = refusal
            return (WOULD_FAIL, diagnostics)
        return (WOULD_RESTORE, diagnostics)

    def _apply(
        self, request: dict[str, Any], plan: dict[str, Any], *, owner_token: str
    ) -> dict[str, Any]:
        """Run the saga body under this process's ownership heartbeat (CF-211 part 2).

        The heartbeat is what lets a reconciler tell "still running here" from "crashed midway": it
        renews the claim on a thread, independently of the blocking driver call, and publishes a
        revocation predicate that stops any further statement being dispatched once the claim is
        lost. Wrapping the whole body means the claim is held from PREPARE through the terminal
        journal transition, which is the interval a reconciler must not replay across.

        The TTL is derived for ENTITY_UNMERGE specifically, so its statement count -- not a shared
        constant -- determines how long an expired claim takes to become recoverable.
        """
        with owned_mutation(
            self.journal, str(request["op_id"]), operation_kind="ENTITY_UNMERGE",
            owner_token=owner_token,
        ):
            return self._apply_owned(request, plan, owner_token=owner_token)

    def _apply_split_refusal(
        self,
        request: dict[str, Any],
        plan: dict[str, Any],
        *,
        op_id: str,
        survivor_uuid: str,
        absorbed_uuid: str,
        owner_token: str,
    ) -> dict[str, Any] | None:
        """The in-apply split guard and fact-peer re-check (Unit 4a), or None to proceed.

        A split may have committed after the pre-check and before PREPARE, and a committed undo
        after GUARD 3 deletes a peer, so the restore would silently skip a fact whose peer
        vanished. Both are re-checked here, before any graph write.
        """
        merge_op_id_raw = request.get("merge_op_id")
        merge_op_id = str(merge_op_id_raw) if merge_op_id_raw is not None else None
        facts = _plan_facts(plan)
        conflict = find_split_blocking_unmerge(
            self.journal,
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            facts=facts,
            merge_op_id=merge_op_id,
            own_op_id=op_id,
        )
        if conflict is not None:
            self.journal.mark_failed(
                op_id,
                owner_token=owner_token,
                reason=f"{SPLIT_SINCE_MERGE}: {split_block_message(conflict)}",
            )
            return _split_refusal(conflict, merge_op_id=merge_op_id, op_id=op_id)

        fact_peers = [peer for _uuid, peer in facts]
        if fact_peers:
            present = self.graph_adapter.peers_exist(fact_peers)
            missing_fact_peers = sorted({u for u in fact_peers if u not in present})
            if missing_fact_peers:
                self.journal.mark_failed(
                    op_id,
                    owner_token=owner_token,
                    reason=(
                        f"{MISSING_PEER}: fact peer(s) missing at apply: "
                        f"{', '.join(missing_fact_peers)}"
                    ),
                )
                return {
                    "restored": 0,
                    "reason": MISSING_PEER,
                    "message": "a fact peer no longer exists; nothing was restored",
                    "diagnostics": {
                        "missing_peers": missing_fact_peers,
                        "merge_op_id": merge_op_id,
                        "op_id": op_id,
                    },
                }
        return None

    def _settle_applied(
        self, op_id: str, merge_op_id: str, observed_fp: str, *, owner_token: str
    ) -> dict[str, Any]:
        """A previous attempt already restored it and crashed before COMMITTED."""
        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=False,
            observed=f"unmerge already applied observed_fp={observed_fp}",
        )
        self._mark_merge_reversed(merge_op_id, owner_token=owner_token)
        done = {"restored": 1, "replayed": True, "op_id": op_id}
        if settled == COMPLETED_BY_OTHER_OWNER:
            done["completed_by_other_owner"] = True
        return done

    def _settle_refused(
        self,
        request: dict[str, Any],
        diag: dict[str, Any],
        fence_reason: str,
        *,
        owner_token: str,
    ) -> dict[str, Any]:
        """Settle a row whose restore the erase fence refused.

        An earlier writer's statement may have landed since classification, so the graph is read
        again. A failed read raises, which leaves the row PREPARED.
        """
        op_id = diag["op_id"]
        observed_fp = merge_state_fingerprint(
            self.graph_adapter.fetch_merge_state(diag["survivor_uuid"], diag["absorbed_uuid"]),
            op_id=op_id,
        )
        if diag["expected_after"] and observed_fp == diag["expected_after"]:
            return self._settle_applied(
                op_id, str(request["merge_op_id"]), observed_fp, owner_token=owner_token
            )
        self.journal.mark_failed(
            op_id, reason=f"{REFUSED_BY_FENCE} ({fence_reason})", owner_token=owner_token
        )
        return {
            "restored": 0, "reason": UNMERGE_REFUSED_BY_ERASE, "op_id": op_id,
            "diagnostics": {"fence_reason": fence_reason},
        }

    def _quarantine_drift(self, diag: dict[str, Any], *, owner_token: str) -> NoReturn:
        """Route a row whose graph state cannot be verified to NEEDS_REVIEW, then raise."""
        op_id, expected_before = diag["op_id"], diag["expected_before"]
        survivor_uuid, absorbed_uuid = diag["survivor_uuid"], diag["absorbed_uuid"]
        self.journal.mark_needs_review(
            op_id,
            observed_error=diag["observed_error"],
            owner_token=owner_token,
        )
        if expected_before is None:
            raise MergeDrift(
                f"op {op_id} has no frozen precondition; NOT mutating (fail closed)"
            )
        raise MergeDrift(
            f"precondition drift for {survivor_uuid} <- {absorbed_uuid} (op {op_id}): the graph "
            f"is in neither the expected before- nor after-state; NOT restoring"
        )

    def _apply_owned(
        self, request: dict[str, Any], plan: dict[str, Any], *, owner_token: str
    ) -> dict[str, Any]:
        outcome, diag = self._classify_replay(request)
        op_id = diag["op_id"]
        survivor_uuid = diag["survivor_uuid"]
        absorbed_uuid = diag["absorbed_uuid"]
        expected_after = diag["expected_after"]
        expected_before = diag["expected_before"]
        observed_fp = diag["observed_fp"]

        if outcome == WOULD_MARK_ALREADY_APPLIED:
            return self._settle_applied(
                op_id, str(request["merge_op_id"]), observed_fp, owner_token=owner_token
            )

        if outcome == WOULD_FAIL:
            self.journal.mark_failed(
                op_id, reason=diag["observed_error"], owner_token=owner_token
            )
            return {
                "restored": 0, "reason": UNMERGE_REFUSED_BY_ERASE, "op_id": op_id,
                "diagnostics": {"fence_reason": diag["fence_reason"]},
            }

        # --- GUARD 4: only the merge's exact before-state may be unmerged. A graph that drifted
        # since the snapshot is PRESERVED and routed to NEEDS_REVIEW, never overwritten (invariant 9).
        #
        # FAIL CLOSED: a request with no frozen precondition cannot be verified, so it must NOT be
        # applied. Waving it through would mutate a possibly-drifted graph with no check at all.
        if outcome == WOULD_NEEDS_REVIEW:
            self._quarantine_drift(diag, owner_token=owner_token)

        # --- SPLIT GUARD INSIDE APPLY (Unit 4a): the pre-check passed before PREPARE, but a split
        # may have committed since. Only reached on WOULD_RESTORE -- the already-applied path above
        # deliberately does not run the guard (a crash after the graph write must settle COMMITTED).
        refusal = self._apply_split_refusal(
            request,
            plan,
            op_id=op_id,
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            owner_token=owner_token,
        )
        if refusal is not None:
            return refusal

        epoch = stored_epoch(request)
        row = self.journal.get(op_id) or {}
        try:
            result = self.graph_adapter.restore_merge_snapshot(
                survivor_uuid=survivor_uuid,
                absorbed_uuid=absorbed_uuid,
                operation_id=op_id,
                read_epoch=-1 if epoch is None else epoch,
                anchor_uuids=snapshot_subject_uuids(request, row.get("before_snapshot_json")),
                **plan,
            )
        except CopyFenced as exc:
            return self._settle_refused(request, diag, exc.reason, owner_token=owner_token)
        except Exception as exc:  # noqa: BLE001
            def _prove_before() -> bool:
                before_fp = merge_state_fingerprint(
                    self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid),
                    op_id=op_id,
                )
                return expected_before is not None and before_fp == expected_before

            close_after_failed_mutation(
                self.journal, op_id, owner_token=owner_token, exc=exc,
                prove_before=_prove_before,
            )
            raise

        after_fp = merge_state_fingerprint(
            self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid), op_id=op_id
        )
        if expected_after and after_fp != expected_after:
            quarantine_after_graph_work(
                self.journal, op_id,
                observed_error=f"unmerge after-state mismatch expected={expected_after} "
                               f"actual={after_fp}",
                owner_token=owner_token,
            )
            raise MergeDrift(
                f"unmerge after-state drift for {survivor_uuid} <- {absorbed_uuid} (op {op_id})"
            )

        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=True,
            observed=f"unmerge restored and verified after_fp={after_fp}",
        )
        self._mark_merge_reversed(str(request["merge_op_id"]), owner_token=owner_token)
        out = dict(result)
        out["op_id"] = op_id
        if settled == COMPLETED_BY_OTHER_OWNER:
            out["completed_by_other_owner"] = True
        return out

    def _mark_merge_reversed(self, merge_op_id: str, *, owner_token: str) -> None:
        try:
            self.journal.mark_reversed(merge_op_id, owner_token=owner_token)
        except Exception as exc:  # noqa: BLE001
            # The unmerge itself is COMMITTED and verified; failing to stamp the forward row is an
            # audit-hygiene problem, not a correctness one. Report, do not raise.
            logger.warning("could not mark merge %s REVERSED: %s", merge_op_id, exc)

    # ------------------------------------------------------------------ CF-20b seam
    def classify_prepared_row(self, row: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """Classify ONE PREPARED journal row. Pure: performs no durable mutation.

        Returns ``(outcome, diagnostics)``. This is the single classification path shared with the
        CF-20b dispatcher and ``reconcile(dry_run=True)``, so a direct dry-run can never disagree
        with it. Outcomes come from ``saga_reconcile_outcomes``. ``observed_error`` is present in
        the diagnostics whenever the outcome is ``WOULD_NEEDS_REVIEW``.
        """
        op_id = str(row["op_id"])
        kind = row.get("operation_kind")
        diagnostics: dict[str, Any] = {
            "op_id": op_id,
            "operation_kind": kind,
        }

        # 1. A row this coordinator does not handle (defensive only -- the dispatcher routes by
        #    kind, and LEGACY_ENTITY_UNMERGE is a DIFFERENT kind a different coordinator owns).
        if kind != "ENTITY_UNMERGE":
            return (SKIP, diagnostics)

        # 2. request_json that will not parse.
        try:
            request = json.loads(row["request_json"])
        except (TypeError, ValueError, KeyError):
            diagnostics["observed_error"] = "unparseable request_json"
            return (WOULD_NEEDS_REVIEW, diagnostics)

        # 3. The pure PREP -- this coordinator is the only one with this step. A dry-run must
        #    prove these reads SUCCEED, not merely that nothing was written: a restorable row only
        #    reaches WOULD_RESTORE if the snapshot loads AND the restore plan builds.
        try:
            body = ms.load_snapshot(ms.loads(row["before_snapshot_json"]))
            plan = self._build_restore_plan(
                ms.decode_node(body["survivor"]), ms.decode_node(body["absorbed"])
            )
        except (TypeError, ValueError, ms.SnapshotSchemaError) as exc:
            diagnostics["observed_error"] = f"unreplayable row: {exc}"
            return (WOULD_NEEDS_REVIEW, diagnostics)

        # 4. The classification itself. A legacy row missing a field must never abort the scan and
        #    hide every newer row behind it. Narrow on purpose: these are the shapes a malformed ROW
        #    produces. A graph outage is not a row defect, and folding it in would let a caller
        #    acting on this outcome quarantine a good row over a transient failure. The dispatcher
        #    catches the rest, so an observe pass still cannot die on one handler.
        try:
            outcome, diag = self._classify_replay(request)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            diagnostics["observed_error"] = f"unclassifiable row: {type(exc).__name__}: {exc}"
            return (WOULD_NEEDS_REVIEW, diagnostics)

        # 4b. The split guard is reported, not turned into a different outcome: a dry-run forecast
        #     of a blocked row is still WOULD_RESTORE, annotated with the blocking split's op id.
        if outcome == WOULD_RESTORE:
            conflict = find_split_blocking_unmerge(
                self.journal,
                survivor_uuid=str(
                    diag.get("survivor_uuid") or request.get("survivor_uuid") or ""
                ),
                absorbed_uuid=str(
                    diag.get("absorbed_uuid") or request.get("absorbed_uuid") or ""
                ),
                facts=_plan_facts(plan),
                merge_op_id=str(diag.get("merge_op_id") or request.get("merge_op_id") or ""),
                own_op_id=op_id,
            )
            if conflict is not None:
                diag["split_conflict"] = conflict.split_op_id

        # 5. The coordinator's own classification. Ensure the shared keys reconcile needs are set.
        if "operation_kind" not in diag:
            diag["operation_kind"] = kind
        return (outcome, diag)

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
        """Restore ONE PREPARED unmerge row. The live counterpart to :meth:`classify_prepared_row`.

        Extracted so the central dispatcher can act on a row it has just CLAIMED. A whole-backlog
        sweep cannot do that: ownership belongs to an individual row, and the claim authorising a
        mutation must immediately precede it.

        **The caller must already hold the right to touch this row.** Ownership is deliberately not
        re-checked here; the only sound place for that check is inside the claim transaction the
        caller holds, and repeating it here would look like a safety net while being a race.

        An unreplayable snapshot quarantines rather than failing: unlike a transient outage, a
        snapshot that cannot be decoded will never decode on a later pass, so retrying it forever
        would starve the backlog instead of surfacing the problem.
        """
        op_id = str(row["op_id"])
        if row.get("operation_kind") != "ENTITY_UNMERGE":
            return SKIPPED, {}
        try:
            request = json.loads(row["request_json"])
            body = ms.load_snapshot(ms.loads(row["before_snapshot_json"]))
            plan = self._build_restore_plan(
                ms.decode_node(body["survivor"]), ms.decode_node(body["absorbed"])
            )
        except (TypeError, ValueError, ms.SnapshotSchemaError) as exc:
            observed = f"unreplayable row: {exc}"
            self.journal.mark_needs_review(
                op_id, observed_error=observed, owner_token=owner_token
            )
            return DRIFTED, {"observed_error": observed}
        try:
            result = self._apply(request, plan, owner_token=owner_token)
            if result.get("completed_by_other_owner"):
                # The row moved under this claim (#404 F-4): not a clean replay.
                return STALE, {"observed_error": "completed by another owner during this claim", "stale": True}
            if result.get("reason") == UNMERGE_REFUSED_BY_ERASE:
                return CLOSED_UNAPPLIED, {"observed_error": UNMERGE_REFUSED_BY_ERASE}
            return REPLAYED, {}
        except StaleTransitionError as exc:
            logger.warning("unmerge saga: op %s moved under the replay (stale): %s", op_id, exc)
            return STALE, {"observed_error": f"stale transition: {exc}", "stale": True}
        except MergeDrift as exc:
            return DRIFTED, {"observed_error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- reported per row; one bad row must not abort
            logger.warning("unmerge saga: replay of op %s failed: %s", op_id, exc)
            return FAILED, {"observed_error": f"{type(exc).__name__}: {exc}"}

    def _reconcile_sweep(self, *, limit: int = 500, dry_run: bool = False) -> dict[str, Any]:
        """Replay every ENTITY_UNMERGE left PREPARED by a crash, or report what WOULD happen.

        ``dry_run=True`` routes every scanned row through ``classify_prepared_row`` -- the single
        classification path shared with the CF-20b dispatcher -- and mutates nothing. The
        classification is the observation contract (CF-20a); the counters stay at zero because
        nothing is replayed, and ``outcomes`` carries the per-row decision.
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
            kind = row.get("operation_kind")
            if dry_run:
                # Every scanned row gets exactly one outcome; a malformed row must not abort the
                # scan (see the note in MergeCoordinator). classify_prepared_row handles the
                # kind-mismatch SKIP, the unparseable request, the pure prep, and the classifier.
                outcome, diag = self.classify_prepared_row(row)
                entry: dict[str, Any] = {
                    "op_id": op_id,
                    "operation_kind": kind,
                    "outcome": outcome,
                }
                if "observed_error" in diag:
                    entry["observed_error"] = diag["observed_error"]
                outcomes.append(entry)
                continue
            # The sweep is only callable by an authority that already owns the rows: act as the row's owner.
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
        if dry_run:
            # replayed/drifted/failed stay 0 in dry-run: they count actions PERFORMED, and a
            # dry-run performs none. The forecast lives in counts/outcomes instead.
            return {
                "replayed": replayed,
                "drifted": drifted,
                "failed": failed,
                "dry_run": True,
                "scanned": scanned,
                "counts": summarize_outcomes(outcomes),
                "outcomes": outcomes,
            }
        result = {"replayed": replayed, "drifted": drifted, "failed": failed}
        if closed:
            result["closed_unapplied"] = closed
        return result


__all__ = [
    "UnmergeCoordinator",
    "NOT_A_COMMITTED_MERGE",
    "NO_SNAPSHOT",
    "SNAPSHOT_ERASED",
    "GRAPH_NOT_IN_MERGE_AFTER_STATE",
    "SURVIVOR_CHANGED_SINCE_MERGE",
    "MISSING_PEER",
    "PREPARE_FAILED",
    "ALREADY_RESTORED",
    "SPLIT_SINCE_MERGE",
    "UNMERGE_REFUSED_BY_ERASE",
    "REFUSED_BY_FENCE",
]
