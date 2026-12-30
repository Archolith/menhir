"""Merge-chain replay and incomplete/orphaned reconciliation repair.

Part of ScalarStateService; composed by menhir.services.scalar_state_service.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.services.scalar_state_service_core import logger

class ScalarReconcileMixin:
    """Merge-chain replay and incomplete/orphaned reconciliation repair."""

    @staticmethod
    def _downstream_index(merges: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Index committed merges by their ABSORBED uuid. A merge chain A->B->C is expressed as
        op1{absorbed:A, survivor:B} and op2{absorbed:B, survivor:C}: op2 is DOWNSTREAM of op1 because
        op2.absorbed == op1.survivor. So `index[survivor]` yields the ops to replay after a given op."""
        index: dict[str, list[dict[str, Any]]] = {}
        for op in merges:
            if str(op.get("op_id") or ""):
                index.setdefault(str(op.get("absorbed_uuid")), []).append(op)
        return index

    def _resolve_unmerge_namespaces(
        self, *, unmerge_op_id: str, merge_op_id: str, allowed: set[str] | None,
    ) -> list[str | None]:
        """Namespaces an unmerge affects: the forward merge's surviving rebind records UNION this
        unmerge's own reconcile markers. The marker source is what survives a
        restore-succeeded/rebuild-failed crash (restore deletes the rebind records), keeping a
        receiptless unmerge discoverable on the next scheduled pass. Filtered by the allowlist."""
        nss = self._assertions.namespaces_for_unmerge(
            unmerge_op_id=unmerge_op_id, merge_op_id=merge_op_id)
        if allowed is not None:
            nss = [ns for ns in nss if ns in allowed]
        return list(nss)

    def _resolve_op_namespaces(
        self, *, merge_op_id: str, absorbed_uuid: str | None, allowed: set[str] | None,
    ) -> list[str | None]:
        """Namespaces a lifecycle op AFFECTS, derived from the op's OWN assertions (its
        :AssertionRebind records + any assertions still on the absorbed uuid) — never from
        survivor-native rows, so a tenant-A merge whose survivor holds unrelated tenant-B assertions
        is a tenant-A op, not a multi-namespace violation. An op legitimately spanning TWO silos yields
        BOTH, and each is reconciled + receipted INDEPENDENTLY (one silo's success cannot certify the
        other). Filtered by an explicit allowlist. Empty = nothing of ours to do."""
        nss = self._assertions.namespaces_for_operation(
            merge_op_id=merge_op_id, absorbed_uuid=absorbed_uuid)
        if allowed is not None:
            nss = [ns for ns in nss if ns in allowed]
        return list(nss)

    def _replay_merge_chain(
        self, op: dict[str, Any], *, downstream: dict[str, list[dict[str, Any]]],
        visited: set[tuple[str | None, str]], namespace: str | None,
        repaired: list[str], errored: list[str], downstream_replayed: list[str],
    ) -> None:
        """Re-run one merge's reconciliation, then WALK FORWARD along the merge lineage and re-run
        every downstream merge — EVEN THOSE WITH A RECEIPT (carried C.3 obligation): if A->B (op1)
        failed but B->C (op2) succeeded, repairing op1 rebinds A's assertions onto B and op2's receipt
        is now stale. `handle_merge` is idempotent, so replaying a completed downstream op is safe.
        `visited` is keyed by (namespace, op_id) so the same op can be reconciled independently per
        silo. PER-OP ISOLATION: an op whose reconciliation raises is recorded in `errored` and its
        downstream is NOT traversed (its assertions did not move), but sibling chains proceed. The root
        (first) op goes to `repaired`; successfully-replayed downstream ops to `downstream_replayed`."""
        queue: list[tuple[dict[str, Any], bool]] = [(op, False)]
        while queue:
            cur, is_down = queue.pop(0)
            op_id = str(cur.get("op_id") or "")
            key = (namespace, op_id)
            if not op_id or key in visited:
                continue
            visited.add(key)
            try:
                self.handle_merge(
                    absorbed_uuid=str(cur.get("absorbed_uuid")),
                    survivor_uuid=str(cur.get("survivor_uuid")),
                    merge_op_id=op_id, namespace=namespace)
            except AssertionRebindFenced:
                # A namespace this op would touch is closed or was not locked: NOTHING moved, so do
                # not traverse its downstream. One line, no traceback: this is expected while an
                # erase runs. A later pass retries the op if it still has a live row to move, or a
                # binding-pending one and no old receipt. Superseded rows alone are never retried.
                errored.append(op_id)
                logger.warning(
                    "reconciliation fenced on merge op_id=%s (ns=%s); a namespace is closed or not "
                    "locked, leaving for retry", op_id, namespace)
                continue
            except CopyFenced as fenced:
                # An erase is running or ran during the rebuild: no receipt, so a later pass
                # replays the op. Its downstream waits with it.
                errored.append(op_id)
                logger.warning(
                    "reconciliation refused on merge op_id=%s (ns=%s): %s; leaving for retry",
                    op_id, namespace, fenced.reason)
                continue
            except Exception:  # noqa: BLE001 - isolate one op; do not traverse its (unmoved) downstream
                errored.append(op_id)
                logger.exception(
                    "reconciliation errored on merge op_id=%s (ns=%s); leaving for retry",
                    op_id, namespace)
                continue
            (downstream_replayed if is_down else repaired).append(op_id)
            for down in downstream.get(str(cur.get("survivor_uuid")), []):
                if (namespace, str(down.get("op_id") or "")) not in visited:
                    queue.append((down, True))

    def _reconcile_split_op(
        self, op: dict[str, Any], *, allowed: set[str] | None,
    ) -> str:
        """Re-check one committed split across the namespaces it affects. Returns 'complete' when
        this call reconciled every receiptless namespace, 'incomplete' when a namespace is missing
        its target, partial, stranded or raised, else 'skipped' (already receipted everywhere)."""
        op_id = str(op.get("op_id") or "")
        original = str(op.get("original_uuid") or "")
        new = str(op.get("new_uuid") or "")
        source_keys = [str(key) for key in (op.get("source_keys") or []) if str(key)]
        nss = self._assertions.namespaces_for_split(
            split_op_id=op_id, original_uuid=original, source_keys=source_keys)
        if allowed is not None:
            nss = [ns for ns in nss if ns in allowed]
        outcome = "skipped"
        for ns in nss:
            if self._assertions.reconcile_complete(
                    op_id, operation_kind="ENTITY_SPLIT", namespace=ns):
                continue
            try:
                result = self.handle_split(
                    original_uuid=original, new_uuid=new, split_op_id=op_id,
                    source_keys=source_keys, namespace=ns)
            except AssertionRebindFenced:
                outcome = "incomplete"
                logger.warning(
                    "reconciliation fenced on split op_id=%s (ns=%s); a namespace is closed or "
                    "not locked, leaving for retry", op_id, ns)
                continue
            except CopyFenced as fenced:
                outcome = "incomplete"
                logger.warning(
                    "reconciliation refused on split op_id=%s (ns=%s): %s; leaving for retry",
                    op_id, ns, fenced.reason)
                continue
            except Exception:  # noqa: BLE001 - isolate one op; do not mask it as repaired
                outcome = "incomplete"
                logger.exception(
                    "reconciliation errored on split op_id=%s (ns=%s); leaving for retry",
                    op_id, ns)
                continue
            if str(result.get("status") or "") == "complete":
                if outcome != "incomplete":
                    outcome = "complete"
            else:
                outcome = "incomplete"
        return outcome

    def _reconcile_split_undo_op(
        self, op: dict[str, Any], *, allowed: set[str] | None,
    ) -> str:
        """Re-check one committed split undo across the namespaces it affects. Returns 'complete'
        when this call completed it everywhere receiptless, 'incomplete' when a namespace raised or
        stayed partial, else 'skipped'."""
        op_id = str(op.get("op_id") or "")
        split_op_id = str(op.get("split_op_id") or "")
        original = str(op.get("original_uuid") or "")
        new = str(op.get("new_uuid") or "")
        nss = self._assertions.namespaces_for_split_undo(
            undo_op_id=op_id, split_op_id=split_op_id, new_uuid=new)
        if allowed is not None:
            nss = [ns for ns in nss if ns in allowed]
        outcome = "skipped"
        for ns in nss:
            if self._assertions.reconcile_complete(
                    op_id, operation_kind="ENTITY_SPLIT_UNDO", namespace=ns):
                continue
            try:
                result = self.handle_split_undo(
                    original_uuid=original, new_uuid=new, split_op_id=split_op_id,
                    undo_op_id=op_id, namespace=ns)
            except AssertionRebindFenced:
                outcome = "incomplete"
                logger.warning(
                    "reconciliation fenced on split undo op_id=%s (ns=%s); a namespace is closed "
                    "or not locked, leaving for retry", op_id, ns)
                continue
            except CopyFenced as fenced:
                outcome = "incomplete"
                logger.warning(
                    "reconciliation refused on split undo op_id=%s (ns=%s): %s; leaving for retry",
                    op_id, ns, fenced.reason)
                continue
            except Exception:  # noqa: BLE001 - isolate one op; do not mask it as repaired
                outcome = "incomplete"
                logger.exception(
                    "reconciliation errored on split undo op_id=%s (ns=%s); leaving for retry",
                    op_id, ns)
                continue
            if not result.get("history_errored"):
                if outcome != "incomplete":
                    outcome = "complete"
            else:
                outcome = "incomplete"
        return outcome

    @staticmethod
    def _repair_split_ops(
        ops: list[dict[str, Any]], reconcile: Callable[..., str], label: str,
        allowed: set[str] | None,
    ) -> tuple[list[str], list[str]]:
        """Run ``reconcile`` on each op; return the (complete, incomplete) op ids."""
        done: dict[str, list[str]] = {"complete": [], "incomplete": []}
        for op in ops or []:
            op_id = str(op.get("op_id") or "")
            if not op_id:
                continue
            try:
                outcome = reconcile(op, allowed=allowed)
            except Exception:  # noqa: BLE001 - a failed lookup must not stop the merge pass
                outcome = "incomplete"
                logger.exception(
                    "reconciliation lookup errored on %s op_id=%s; leaving for retry", label, op_id)
            if outcome in done:
                done[outcome].append(op_id)
        return done["complete"], done["incomplete"]

    def repair_split_reconciliations(
        self, *, committed_splits: list[dict[str, Any]],
        committed_split_undos: list[dict[str, Any]],
        allowed_namespaces: set[str] | None = None,
    ) -> dict[str, Any]:
        """Repair pass for committed splits and split undos lacking a receipt of their OWN kind in
        a discovered namespace (splits FIRST, then undos). Inputs are the journal reads: splits
        ``[{op_id, original_uuid, new_uuid, source_keys}]``, undos ``[{op_id, split_op_id,
        original_uuid, new_uuid}]``. Each op is checked per namespace and skipped on its own
        complete receipt; an op whose target is missing, is partial, stranded or errored is
        returned incomplete. PER-OP ISOLATION like the merge pass: a fenced op logs one warning
        line, any other failure is logged, and unrelated ops proceed. Idempotent."""
        split_complete, split_incomplete = self._repair_split_ops(
            committed_splits, self._reconcile_split_op, "split", allowed_namespaces)
        undo_complete, undo_incomplete = self._repair_split_ops(
            committed_split_undos, self._reconcile_split_undo_op, "split undo", allowed_namespaces)
        return {
            "split_op_ids": split_complete,
            "split_undo_op_ids": undo_complete,
            "incomplete_split_op_ids": split_incomplete,
            "incomplete_split_undo_op_ids": undo_incomplete,
        }

    def _replay_unmerge(
        self, op: dict[str, Any], *, namespace: str | None,
        repaired: list[str], errored: list[str],
    ) -> None:
        """Re-run one unmerge's reconciliation; a failure or refusal writes no receipt."""
        op_id = str(op.get("op_id") or "")
        try:
            self.handle_unmerge(
                survivor_uuid=str(op.get("survivor_uuid")),
                absorbed_uuid=str(op.get("absorbed_uuid")),
                merge_op_id=str(op.get("merge_op_id")), unmerge_op_id=op_id, namespace=namespace)
            repaired.append(op_id)
        except AssertionRebindFenced:
            errored.append(op_id)
            logger.warning(
                "reconciliation fenced on unmerge op_id=%s (ns=%s); a namespace is closed or not "
                "locked, leaving for retry", op_id, namespace)
        except CopyFenced as fenced:
            errored.append(op_id)
            logger.warning(
                "reconciliation refused on unmerge op_id=%s (ns=%s): %s; leaving for retry",
                op_id, namespace, fenced.reason)
        except Exception:  # noqa: BLE001 - isolate one unmerge; others + orphan pass proceed
            errored.append(op_id)
            logger.exception(
                "reconciliation errored on unmerge op_id=%s (ns=%s); leaving for retry",
                op_id, namespace)

    def repair_incomplete_reconciliations(
        self, *, committed_merges: list[dict[str, Any]] | None = None,
        committed_unmerges: list[dict[str, Any]] | None = None,
        committed_splits: list[dict[str, Any]] | None = None,
        committed_split_undos: list[dict[str, Any]] | None = None,
        allowed_namespaces: set[str] | None = None,
    ) -> dict[str, Any]:
        """Repair pass (blocker 3/4 + C.4.4 transitive): re-run scalar reconciliation for every
        committed lifecycle op lacking a receipt of its OWN kind — covering the rebind-ok/rebuild-failed
        merge (no dead subject_uuid) AND the committed-unmerge-whose-scalar-hook-failed. Each op's
        NAMESPACE is derived fail-closed from its own assertions (not a caller default), scoping rebind/
        fold/rebuild to that silo; an op outside an explicit `allowed_namespaces` allowlist is skipped,
        and an op spanning >1 namespace is errored (never guessed). TRANSITIVE: re-running a merge also
        replays every downstream merge in its lineage. PER-OP ISOLATION: one failing op is recorded in
        `errored_*` (no receipt) while unrelated roots proceed. Inputs come from the operations journal:
        committed_merges [{op_id, absorbed_uuid, survivor_uuid}] (FULL lineage), committed_unmerges
        [{op_id, merge_op_id, absorbed_uuid, survivor_uuid}], committed_splits [{op_id, original_uuid,
        new_uuid, source_keys}], committed_split_undos [{op_id, split_op_id, original_uuid, new_uuid}].
        Idempotent."""
        # ORDER MATTERS: splits and their undos run BEFORE merges/unmerges. A later merge of O would
        # otherwise carry off the claims that belong to N, and an unmerge must see the claims an undo
        # already returned to O.
        splits = self.repair_split_reconciliations(
            committed_splits=list(committed_splits or []),
            committed_split_undos=list(committed_split_undos or []),
            allowed_namespaces=allowed_namespaces)
        merges = [op for op in (committed_merges or []) if str(op.get("op_id") or "")]
        downstream = self._downstream_index(merges)
        visited: set[tuple[str | None, str]] = set()
        repaired_merges: list[str] = []
        errored_merges: list[str] = []
        downstream_replayed: list[str] = []
        for op in merges:
            op_id = str(op.get("op_id"))
            # Each affected silo is checked and repaired INDEPENDENTLY: a receipt for tenant-A does not
            # mark tenant-B complete, so a partially-failed multi-silo op is still found.
            for ns in self._resolve_op_namespaces(
                    merge_op_id=op_id, absorbed_uuid=str(op.get("absorbed_uuid")),
                    allowed=allowed_namespaces):
                if self._assertions.reconcile_complete(
                        op_id, operation_kind="ENTITY_MERGE", namespace=ns):
                    continue
                if (ns, op_id) in visited:
                    continue
                self._replay_merge_chain(
                    op, downstream=downstream, visited=visited, namespace=ns,
                    repaired=repaired_merges, errored=errored_merges,
                    downstream_replayed=downstream_replayed)
        repaired_unmerges: list[str] = []
        errored_unmerges: list[str] = []
        for op in committed_unmerges or []:
            op_id = str(op.get("op_id") or "")
            if not op_id:
                continue
            # an unmerge's affected silos come from the FORWARD merge's rebind records (the exact rows
            # it will restore) UNION its own reconcile markers — never from either entity's current
            # assertions. The marker source covers the restore-ok/rebuild-failed crash, where restore
            # already deleted the rebind records but the op is still receiptless.
            for ns in self._resolve_unmerge_namespaces(
                    unmerge_op_id=op_id, merge_op_id=str(op.get("merge_op_id")),
                    allowed=allowed_namespaces):
                if self._assertions.reconcile_complete(
                        op_id, operation_kind="ENTITY_UNMERGE", namespace=ns):
                    continue
                self._replay_unmerge(
                    op, namespace=ns, repaired=repaired_unmerges, errored=errored_unmerges)
        # downstream ops replayed only because an upstream op was repaired (excl. those that are roots).
        downstream_only = sorted(set(downstream_replayed) - set(repaired_merges))
        return {"repaired": (len(repaired_merges) + len(repaired_unmerges)
                             + len(splits["split_op_ids"]) + len(splits["split_undo_op_ids"])),
                "merge_op_ids": repaired_merges, "unmerge_op_ids": repaired_unmerges,
                "errored_merge_op_ids": sorted(set(errored_merges)),
                "errored_unmerge_op_ids": sorted(set(errored_unmerges)),
                "downstream_replayed_op_ids": downstream_only,
                "split_op_ids": splits["split_op_ids"],
                "split_undo_op_ids": splits["split_undo_op_ids"],
                "incomplete_split_op_ids": splits["incomplete_split_op_ids"],
                "incomplete_split_undo_op_ids": splits["incomplete_split_undo_op_ids"]}

    @staticmethod
    def _terminal_survivor(op: dict[str, Any], op_by_absorbed: dict[str, dict[str, Any]]) -> str:
        """Walk a merge chain forward to its FINAL survivor. `op_by_absorbed` maps an absorbed uuid to
        the op that absorbed it, so if survivor S was itself later absorbed, follow to that op's
        survivor. Cycle-guarded."""
        seen: set[str] = set()
        survivor = str(op.get("survivor_uuid") or "")
        while survivor in op_by_absorbed and survivor not in seen:
            seen.add(survivor)
            survivor = str(op_by_absorbed[survivor].get("survivor_uuid") or "")
        return survivor

    def repair_orphaned_assertions(
        self, *, committed_merges: list[dict[str, Any]] | None = None,
        allowed_namespaces: set[str] | None = None, limit: int = 200,
    ) -> dict[str, Any]:
        """Scheduled orphan-rebind pass (carried C.3 obligation): resolve assertions whose subject
        Entity no longer exists — orphaned by a merge whose post-commit rebind never ran — to their
        surviving entity via merge lineage, then rebind + rebuild TRANSITIVELY along the chain. Each
        orphan work item is `{subject_uuid, namespace}`; the View is rebuilt/retired in the orphan's OWN
        durable namespace (never the default silo). `allowed_namespaces` is a fail-closed allowlist
        (also applied in the query). `committed_merges` is the FULL merge lineage (its `limit` is a
        history cap, independent of the orphan work `limit`). FAIL-CLOSED SURVIVOR: the chain's terminal
        survivor Entity must exist — a chain ending at another deleted entity stays `unresolved`, never
        reported repaired against a dead uuid. An orphan with no lineage is `unresolved` too. Per-row
        exceptions are isolated (`errored`). EVERY examined orphan is stamped so a bounded scan is
        eventually complete. Idempotent."""
        ns_arg = sorted(allowed_namespaces) if allowed_namespaces is not None else None
        work = self._assertions.orphaned_assertions(namespaces=ns_arg, limit=limit)
        if not work:
            return {"orphans": 0, "repaired": [], "unresolved": [], "errored": [],
                    "replayed_op_ids": []}
        # Stamp EVERY examined orphan up front — BEFORE the repair relocates it. The stamp query
        # matches by (subject_uuid, namespace); a successful rebind moves the assertion off its dead
        # subject_uuid onto the live survivor, so a stamp applied AFTER the repair would silently match
        # nothing for exactly the repaired rows (the common success case) and never advance their
        # frontier. Rebind only sets subject_uuid/rebound_at, so the stamp rides along on the moved
        # node. Stamping here (not per-outcome) keeps the contract literal: regardless of
        # repaired/unresolved/errored, an examined orphan is stamped so a bounded scan is eventually
        # complete and no sibling starves. Keyed by (subject_uuid, namespace) so tenant-A never stamps
        # tenant-B on a shared dead uuid.
        examined = [
            {"subject_uuid": str(item.get("subject_uuid") or ""), "namespace": item.get("namespace")}
            for item in work if str(item.get("subject_uuid") or "")
        ]
        if examined:
            self._assertions.mark_orphan_repair_attempted(examined, at=_utc_now_iso())
        merges = [op for op in (committed_merges or []) if str(op.get("op_id") or "")]
        downstream = self._downstream_index(merges)
        op_by_absorbed: dict[str, dict[str, Any]] = {}
        for op in merges:
            op_by_absorbed.setdefault(str(op.get("absorbed_uuid")), op)   # the op that absorbed it
        visited: set[tuple[str | None, str]] = set()
        replayed: list[str] = []
        chain_errored: list[str] = []
        repaired: list[str] = []
        unresolved: list[str] = []
        errored: list[str] = []
        for item in work:
            orphan = str(item.get("subject_uuid") or "")
            row_ns = item.get("namespace")
            if not orphan:
                continue
            if allowed_namespaces is not None and row_ns not in allowed_namespaces:
                unresolved.append(orphan)   # defensive: never touch a row outside the allowlist
                continue
            op = op_by_absorbed.get(orphan)
            if op is None:
                unresolved.append(orphan)   # no lineage -> cannot resolve a survivor
                continue
            # fail-closed survivor: the terminal survivor Entity must exist. Checked UUID-GLOBALLY,
            # matching assertion binding's identity semantics — canonical entities are not
            # tenant-scoped; namespace applies to the assertions and Views we then rebuild.
            terminal = self._terminal_survivor(op, op_by_absorbed)
            if not terminal or not self._assertions.entity_exists(terminal):
                unresolved.append(orphan)   # chain ends at a dead entity -> leave for an operator
                continue
            before_err = len(chain_errored)
            self._replay_merge_chain(
                op, downstream=downstream, visited=visited, namespace=row_ns,
                repaired=[], errored=chain_errored, downstream_replayed=replayed)
            if len(chain_errored) > before_err:
                errored.append(orphan)      # this orphan's chain hit a per-op failure
            else:
                repaired.append(orphan)
        return {"orphans": len(work), "repaired": repaired, "unresolved": unresolved,
                "errored": errored, "replayed_op_ids": sorted(op for _ns, op in visited)}
