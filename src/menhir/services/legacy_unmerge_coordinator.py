"""LEGACY_ENTITY_UNMERGE -- degraded, manifest-gated recovery of a pre-journal merge (plan Phase 5).

Merges performed before the Phase 4 lossless snapshot left only a lossy audit entry. They can be
PARTIALLY reversed. They can never be exactly reversed. The danger this lane is built to avoid is
handing back a partially-restored graph and letting an operator believe it is repaired.

So the contract is deliberately hostile to accidents:

* **Manifest-gated.** It refuses to touch anything not named in an explicit ``absorbed_uuids``
  manifest. There is no "reverse everything" mode.
* **Acknowledged degradation.** The caller must pass ``acknowledge_degraded=True``. Without it the
  operation reports what it *would* do, and what it *cannot* do, and stops.
* **It never claims exactness.** Every result carries ``exact: False`` and the explicit list of state
  classes the snapshot structurally cannot restore.
* **Journaled, owned and atomic** exactly like the exact lane: PREPARED before mutation, the
  restore performed inside ``owned_mutation`` so the writer's claim is held and its revocation
  predicate published, one atomic restore, after-state verified before COMMITTED. The ownership
  half was missing until CF-232 -- this bullet asserted it while the code did not do it.

Lineage-only records (a merge with no snapshot at all) cannot enter this lane. They are
nonrecoverable, and the inventory reports them as such rather than inventing a before-state.
"""

from __future__ import annotations

import logging
import uuid as uuidlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from menhir.domain import legacy_snapshot as ls
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_watermark import snapshot_subject_uuids
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.saga_erasure_epoch import EPOCH_KEY, REFUSED_BY_FENCE
from menhir.services.saga_writer_heartbeat import owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    close_after_failed_mutation,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.services.merge_coordinator import (
    MergeDrift,
    _canonical,
    merge_state_fingerprint,
    pair_key,
)
from menhir.services.split_unmerge_guard import (
    SPLIT_SINCE_MERGE,
    SplitBlock,
    find_split_blocking_unmerge,
    split_block_message,
)
from menhir.services.unmerge_coordinator import UNMERGE_REFUSED_BY_ERASE
from menhir.clock import utc_now_iso as _utc_now_iso

logger = logging.getLogger(__name__)

NOT_IN_MANIFEST = "NOT_IN_MANIFEST"
DEGRADATION_NOT_ACKNOWLEDGED = "DEGRADATION_NOT_ACKNOWLEDGED"
NO_LEGACY_SNAPSHOT = "NO_LEGACY_SNAPSHOT"
MALFORMED_SNAPSHOT = "MALFORMED_SNAPSHOT"
SURVIVOR_MISSING = "SURVIVOR_MISSING"
ALREADY_PRESENT = "ALREADY_PRESENT"
MISSING_PEER = "MISSING_PEER"
PREPARE_FAILED = "PREPARE_FAILED"


def _planned_relationships(entry: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    """The absorbed node's edges to rebuild, including its episode and retention links."""
    out_rels, in_rels = ls.relationships(entry)
    # Episodes that mentioned the absorbed node come back as incoming MENTIONS edges.
    in_rels = in_rels + [
        {"type": "MENTIONS", "peer_uuid": ep, "properties": {}}
        for ep in ls.absorbed_episodes(entry)
    ]
    in_rels = in_rels + [
        {"type": "RETENTION_SOURCE", "peer_uuid": source, "properties": {}}
        for source in ls.absorbed_retention_sources(entry)
    ]
    return out_rels, in_rels


def _legacy_split_refusal(
    block: SplitBlock,
    degradations: list[str],
    *,
    op_id: str | None = None,
) -> dict[str, Any]:
    """SPLIT_SINCE_MERGE refusal for the legacy lane, keeping exact=False and degradations."""
    diagnostics: dict[str, Any] = {
        "merge_op_id": None,
        "split_op_id": block.split_op_id,
        "original_uuid": block.original_uuid,
        "rule": block.rule,
    }
    if op_id is not None:
        diagnostics["op_id"] = op_id
    return {
        "restored": 0,
        "exact": False,
        "reason": SPLIT_SINCE_MERGE,
        "message": split_block_message(block),
        "degradations": degradations,
        "diagnostics": diagnostics,
    }




@dataclass
class LegacyUnmergeCoordinator:
    """Degraded recovery for merges that predate the lossless snapshot."""

    graph_adapter: Any
    journal: GraphOperationsJournal
    telemetry_store: Any = None

    def __post_init__(self) -> None:
        self.journal._ensure_ready()
        if self.telemetry_store is None:
            from menhir.infrastructure.telemetry import telemetry_store

            self.telemetry_store = telemetry_store

    def _load_entry(
        self, absorbed_uuid: str
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """One read of the audit entry: ``(refusal, raw snapshot, parsed entry)``."""
        rows = self.telemetry_store.fetch_merge_audit(absorbed_uuid=absorbed_uuid, limit=1)
        if not rows:
            return {
                "restored": 0, "exact": False, "reason": NO_LEGACY_SNAPSHOT,
                "diagnostics": {
                    "absorbed_uuid": absorbed_uuid,
                    "note": "lineage-only: no snapshot exists, so this merge is NOT recoverable",
                },
            }, "", {}
        try:
            entry = ls.parse(rows[0]["snapshot_json"])
        except ls.LegacySnapshotError as exc:
            return {
                "restored": 0, "exact": False, "reason": MALFORMED_SNAPSHOT,
                "diagnostics": {"absorbed_uuid": absorbed_uuid, "error": str(exc)},
            }, "", {}
        return None, rows[0]["snapshot_json"], entry

    def _preview(
        self,
        absorbed_uuid: str,
        survivor_uuid: str,
        read_epoch: int,
        snapshot_json: str,
        plan: dict[str, Any],
        degradations: list[str],
    ) -> dict[str, Any]:
        """The result without acknowledgement: the plan, or the erase fence's refusal."""
        fence_reason = self.graph_adapter.undo_copy_refusal(
            survivor_uuid,
            read_epoch=read_epoch,
            anchor_uuids=snapshot_subject_uuids(
                {"survivor_uuid": survivor_uuid, "absorbed_uuid": absorbed_uuid}, snapshot_json
            ),
        )
        if fence_reason is not None:
            return {
                "restored": 0, "exact": False, "reason": UNMERGE_REFUSED_BY_ERASE,
                "degradations": degradations,
                "diagnostics": {"fence_reason": fence_reason},
            }
        return {
            "restored": 0, "exact": False, "reason": DEGRADATION_NOT_ACKNOWLEDGED,
            "degradations": degradations,
            "would_restore": {
                "absorbed_uuid": absorbed_uuid,
                "survivor_uuid": survivor_uuid,
                "labels": plan["absorbed_labels"],
                "properties": sorted(plan["absorbed_properties"]),
                "out_relationships": len(plan["out_rels"]),
                "in_relationships": len(plan["in_rels"]),
                "survivor_restored": False,
            },
        }

    # ------------------------------------------------------------------ public API
    def _precheck_refusal(
        self, survivor_uuid: str, absorbed_uuid: str, degradations: list[str]
    ) -> dict[str, Any] | None:
        """The graph-state and split refusals checked before anything is planned."""
        state = self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid)
        if not state.get("survivor_present"):
            return {
                "restored": 0, "exact": False, "reason": SURVIVOR_MISSING,
                "degradations": degradations,
                "diagnostics": {"survivor_uuid": survivor_uuid},
            }
        if state.get("absorbed_present"):
            return {
                "restored": 0, "exact": False, "reason": ALREADY_PRESENT,
                "degradations": degradations,
                "diagnostics": {"absorbed_uuid": absorbed_uuid},
            }

        # --- SPLIT GUARD (Unit 4a): G1 only. The legacy lane has no merge op to prove a split
        # older than, so any standing split of the survivor refuses, acknowledged or not.
        conflict = find_split_blocking_unmerge(
            self.journal,
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            facts=(),
            merge_op_id=None,
        )
        if conflict is not None:
            return _legacy_split_refusal(conflict, degradations)
        return None

    def _late_split_refusal(
        self,
        op_id: str,
        survivor_uuid: str,
        absorbed_uuid: str,
        degradations: list[str],
        *,
        owner_token: str,
    ) -> dict[str, Any] | None:
        # G1 re-check just before the graph write: a split may have appeared after the
        # pre-check. Refuse here by mark_failed; nothing has been written.
        conflict = find_split_blocking_unmerge(
            self.journal,
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            facts=(),
            merge_op_id=None,
            own_op_id=op_id,
        )
        if conflict is not None:
            self.journal.mark_failed(
                op_id,
                owner_token=owner_token,
                reason=f"{SPLIT_SINCE_MERGE}: {split_block_message(conflict)}",
            )
            return _legacy_split_refusal(conflict, degradations, op_id=op_id)
        return None

    def unmerge_legacy(
        self,
        absorbed_uuid: str,
        *,
        manifest: list[str],
        acknowledge_degraded: bool = False,
    ) -> dict[str, Any]:
        """Partially reverse ONE historical merge, from an approved manifest.

        Returns a result that ALWAYS carries ``exact: False`` and ``degradations`` -- the classes of
        state this snapshot cannot restore. A caller cannot get a restoration out of this method
        without being told, in the same breath, what it did not get back.
        """
        if absorbed_uuid not in set(manifest or []):
            return {
                "restored": 0, "exact": False, "reason": NOT_IN_MANIFEST,
                "diagnostics": {"absorbed_uuid": absorbed_uuid},
            }

        # Read order (ADR 0028): the survivor's erase epoch and the erasure watermark first, then
        # the audit entry the plan is built from. The first read only finds the survivor.
        refusal, _, entry = self._load_entry(absorbed_uuid)
        if refusal is not None:
            return refusal
        survivor_uuid = str(entry["survivor_uuid"])
        current_epoch = self.graph_adapter.read_merge_copy_epoch(survivor_uuid)
        # -1 matches no epoch; a missing survivor is refused by the state check below.
        read_epoch = -1 if current_epoch is None else current_epoch
        watermark = self.journal.read_erasure_watermark()
        refusal, snapshot_json, entry = self._load_entry(absorbed_uuid)
        if refusal is not None:
            return refusal
        if str(entry["survivor_uuid"]) != survivor_uuid:
            return {
                "restored": 0, "exact": False, "reason": PREPARE_FAILED,
                "diagnostics": {"error": "the merge audit entry changed while it was read"},
            }

        degradations = ls.degradations(entry)

        refusal = self._precheck_refusal(survivor_uuid, absorbed_uuid, degradations)
        if refusal is not None:
            return refusal

        out_rels, in_rels = _planned_relationships(entry)

        peer_uuids = [r["peer_uuid"] for r in out_rels + in_rels]
        present = self.graph_adapter.peers_exist(peer_uuids)
        missing = sorted({u for u in peer_uuids if u not in present})
        if missing:
            return {
                "restored": 0, "exact": False, "reason": MISSING_PEER,
                "degradations": degradations,
                "diagnostics": {"missing_peers": missing},
            }

        plan = {
            # The legacy snapshot never recorded labels. :Entity is the only defensible assumption
            # (it is what the old restore did) and OMITS_NODE_LABELS says so out loud.
            "absorbed_labels": ["Entity"],
            "absorbed_properties": ls.absorbed_properties(entry),
            "out_rels": out_rels,
            "in_rels": in_rels,
            # The survivor's pre-merge state was never captured, so there is nothing to restore.
            # An empty map makes `SET s += $props` a no-op -- we do NOT guess at prior values.
            "survivor_properties": {},
            "rebound_episodes": ls.rebound_episodes(entry),
            "rebound_retention_sources": ls.rebound_retention_sources(entry),
        }

        if not acknowledge_degraded:
            return self._preview(absorbed_uuid, survivor_uuid, read_epoch, snapshot_json, plan,
                                 degradations)

        op_id = uuidlib.uuid4().hex
        merged_fp = merge_state_fingerprint(
            {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True},
            op_id=op_id,
        )
        restored_fp = merge_state_fingerprint(
            {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False},
            op_id=op_id,
        )
        request = {
            "op_id": op_id,
            "survivor_uuid": survivor_uuid,
            "absorbed_uuid": absorbed_uuid,
            "degradations": degradations,
            "requested_at": _utc_now_iso(),
            "expected_before_sha256": merged_fp,
            EPOCH_KEY: read_epoch,
        }

        token = oo.new_claim_token()
        try:
            self.journal.prepare(
                operation_kind="LEGACY_ENTITY_UNMERGE",
                request_json=_canonical(request),
                target_uuid=absorbed_uuid,
                target_key=pair_key(survivor_uuid, absorbed_uuid),
                before_snapshot_json=snapshot_json,
                erasure_watermark=watermark,
                expected_after_sha256=restored_fp,
                op_id=op_id,
                owner_token=token,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "restored": 0, "exact": False, "reason": PREPARE_FAILED,
                "degradations": degradations, "diagnostics": {"error": str(exc)},
            }

        # CF-232: the mutation window runs under `owned_mutation`, exactly as the five sibling
        # coordinators do. It holds the writer's claim AND publishes the revocation predicate that
        # `Neo4jRepository.execute` consults; without it the lease was never renewed during the
        # restore and `_revocation` stayed at its default `None`, so every statement dispatched
        # unconditionally.
        #
        # This lane was safe only by a mechanism in ANOTHER module -- `saga_reconcile_dispatcher`
        # maps LEGACY_ENTITY_UNMERGE to a disposition that always quarantines and never replays, so
        # there was no concurrent writer to protect against. That is a fact about the dispatcher,
        # not about this code, and the module docstring asserted the opposite mechanism. The safety
        # argument now lives where the mutation does.
        #
        # `LEGACY_ENTITY_UNMERGE` is already registered in `SAGA_STATEMENT_COUNTS` at 1, which is
        # correct: `correlation_queries.restore_merge_snapshot` issues exactly one `execute`.
        with owned_mutation(
            self.journal, op_id, operation_kind="LEGACY_ENTITY_UNMERGE", owner_token=token
        ):
            refusal = self._late_split_refusal(
                op_id, survivor_uuid, absorbed_uuid, degradations, owner_token=token
            )
            if refusal is not None:
                return refusal
            try:
                result = self.graph_adapter.restore_merge_snapshot(
                    survivor_uuid=survivor_uuid,
                    absorbed_uuid=absorbed_uuid,
                    operation_id=op_id,
                    read_epoch=read_epoch,
                    anchor_uuids=snapshot_subject_uuids(request, snapshot_json),
                    **plan,
                )
            except CopyFenced as exc:
                self.journal.mark_failed(
                    op_id,
                    reason=f"{REFUSED_BY_FENCE} ({exc.reason})",
                    owner_token=token,
                )
                return {
                    "restored": 0, "exact": False, "reason": UNMERGE_REFUSED_BY_ERASE,
                    "op_id": op_id, "degradations": degradations,
                    "diagnostics": {"fence_reason": exc.reason},
                }
            except Exception as exc:  # noqa: BLE001
                close_after_failed_mutation(
                    self.journal,
                    op_id,
                    owner_token=token,
                    exc=exc,
                    prove_before=lambda: merge_state_fingerprint(
                        self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid),
                        op_id=op_id,
                    ) == request["expected_before_sha256"],
                )
                raise

            after_fp = merge_state_fingerprint(
                self.graph_adapter.fetch_merge_state(survivor_uuid, absorbed_uuid), op_id=op_id
            )
            if after_fp != restored_fp:
                quarantine_after_graph_work(
                    self.journal, op_id,
                    observed_error=f"legacy unmerge after-state mismatch: {after_fp}",
                    owner_token=token,
                )
                raise MergeDrift(f"legacy unmerge after-state drift (op {op_id})")

            settled = commit_or_settle(
                self.journal, op_id, owner_token=token, after_graph_work=True,
                observed=f"legacy unmerge restore verified: {after_fp}",
            )
        out = dict(result)
        if settled == COMPLETED_BY_OTHER_OWNER:
            out["completed_by_other_owner"] = True
        out.update({
            "op_id": op_id,
            # Non-negotiable: this lane NEVER reports an exact round trip.
            "exact": False,
            "degradations": degradations,
            "survivor_restored": False,
        })
        return out


__all__ = [
    "LegacyUnmergeCoordinator",
    "NOT_IN_MANIFEST",
    "DEGRADATION_NOT_ACKNOWLEDGED",
    "NO_LEGACY_SNAPSHOT",
    "MALFORMED_SNAPSHOT",
    "SURVIVOR_MISSING",
    "ALREADY_PRESENT",
    "MISSING_PEER",
    "PREPARE_FAILED",
    "SPLIT_SINCE_MERGE",
]
