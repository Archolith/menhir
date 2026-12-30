"""Pending-deletion repair, due activation, and merge/unmerge handling.

Part of ScalarStateService; composed by menhir.services.scalar_state_service.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from menhir.infrastructure import consolidation_audit as _audit
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.saga_revocation import SagaOwnershipRevoked
from menhir.services.scalar_state_service_core import logger, _projection_complete

def _canonical_namespaces(raw: list[Any]) -> list[str]:
    """Distinct silo names, in order; no evidence at all means the default silo."""
    return list(dict.fromkeys(normalize_namespace(ns) for ns in raw)) or [DEFAULT_NAMESPACE]


#: Rebuilds of one receipt before it is left pending because its assertions keep changing.
_REBUILD_ATTEMPTS = 3


class ScalarRepairMixin:
    """Pending-deletion repair, due activation, and merge/unmerge handling."""

    def repair_pending_deletions(
        self,
        *,
        operation_id: str | None = None,
        namespaces: list[str] | None = None,
        limit: int = 200,
        as_of: datetime | None = None,
        erase_op_id: str | None = None,
        operation_kinds: list[str] | None = None,
        skip_erasing: bool = False,
    ) -> dict[str, Any]:
        """Finish delete-triggered scalar reprojection from durable pending receipts (G20).

        A receipt is completed only after the affected subject+namespace has been re-folded.  A
        failed rebuild leaves it pending for the next immediate retry or scheduler pass.  With an
        explicit ``as_of`` all rows share it, so future assertions cannot activate early; without one
        each rebuild uses the current time, so a value stored during the pass is not ignored.
        ``skip_erasing`` leaves the receipts of a namespace that lists an erase for a later pass.
        A receipt whose rebuild the erase fence refuses (ADR 0028) stays pending and is reported
        in ``refused``, not in ``failed``.
        """
        optional = {"erase_op_id": erase_op_id, "operation_kinds": operation_kinds,
                    "skip_erasing": skip_erasing or None}
        selection: dict[str, Any] = {k: v for k, v in optional.items() if v is not None}
        work = self._assertions.pending_projection_repairs(
            operation_id=operation_id, namespaces=namespaces, limit=limit, **selection)
        repaired: list[str] = []
        failed: list[dict[str, str]] = []
        refused: list[str] = []
        for row in work:
            repair_key = str(row.get("repair_key") or "")
            subject_uuid = str(row.get("subject_uuid") or "")
            namespace = row.get("namespace")
            if not repair_key or not subject_uuid:
                failed.append({"repair_key": repair_key, "error": "invalid repair receipt"})
                continue
            try:
                # Deletions ALWAYS rebuild history (cleanup must be complete regardless of
                # the feature flag — a stale history View on deleted data is a data leak).
                result = self._rebuild_unchanged(subject_uuid, namespace=namespace, as_of=as_of)
                if result is None:
                    failed.append({
                        "repair_key": repair_key,
                        "error": "assertions kept changing; receipt left pending for retry",
                    })
                    continue
                # Do NOT mark complete unless every enabled projection explicitly completed —
                # leave the deletion receipt pending for scheduler retry.
                if not _projection_complete(result):
                    failed.append({
                        "repair_key": repair_key,
                        "error": "projection rebuild incomplete; receipt left pending for retry",
                    })
                    continue
                if self._assertions.mark_projection_repair_complete(repair_key):
                    repaired.append(repair_key)
            except SagaOwnershipRevoked:
                raise  # a revoked owner stops here; the receipt stays pending
            except CopyFenced as fenced:
                refused.append(repair_key)
                logger.info(
                    "scalar deletion repair refused for %s (namespace=%s): %s; receipt stays pending",
                    repair_key, normalize_namespace(namespace), fenced.reason)
            except Exception as exc:  # noqa: BLE001 - receipt deliberately remains pending
                # Type only: the text can quote content an erase is removing.
                logger.warning(
                    "scalar deletion repair failed for %s: %s", repair_key, type(exc).__name__)
                failed.append({"repair_key": repair_key, "error": f"{type(exc).__name__}: {exc}"})
        return {"repaired": repaired, "failed": failed, "refused": refused, "examined": len(work)}

    def _rebuild_unchanged(
        self, subject_uuid: str, *, namespace: str | None, as_of: datetime | None,
    ) -> dict[str, Any] | None:
        """Rebuild a subject, again if its assertions changed meanwhile; None if they kept changing.

        Writers are admitted while a repair runs. One can store a value and rebuild between this
        rebuild's fold and its View write, which then puts the older value back. The writer stores
        before it rebuilds, so the read after our write sees that value.
        """
        for _ in range(_REBUILD_ATTEMPTS):
            before = self._assertion_snapshot(subject_uuid, namespace)
            result = self.rebuild_scalar_projections(
                subject_uuid, namespace=namespace, as_of=as_of or datetime.now(timezone.utc),
                source="scalar-delete-repair",
                # Deletion cleanup is unconditional when the sink exposes history.  A
                # legacy state-only sink has no stored history surface to clean, so it is
                # still a valid state-only repair rather than a permanently failing marker.
                history_enabled=hasattr(self._views, "record_scalar_history"))
            if self._assertion_snapshot(subject_uuid, namespace) == before:
                return result
        return None

    def _assertion_snapshot(self, subject_uuid: str, namespace: str | None) -> list[str]:
        """The rows a rebuild folds, in a form that does not depend on their order."""
        rows = self._assertions.materializable_assertions_for_entity(
            subject_uuid, namespace=namespace)
        return sorted(json.dumps(dict(row), sort_keys=True, default=str) for row in rows)

    def activate_due_assertions(
        self,
        *,
        as_of: datetime | None = None,
        namespaces: list[str] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Claim future assertions whose valid_at has arrived, then rebuild their projections."""
        evaluation_time = as_of or datetime.now(timezone.utc)
        claimed = self._assertions.claim_due_scalar_activations(
            as_of=evaluation_time.isoformat(), namespaces=namespaces, limit=limit)
        # A receipt with no namespace is checked against the default fence here; that can only
        # postpone it, and the View write checks the fence that counts.
        repaired = self.repair_pending_deletions(
            namespaces=namespaces, limit=limit, as_of=evaluation_time, skip_erasing=True)
        return {"claimed": len(claimed), **repaired}

    def handle_merge(
        self, *, absorbed_uuid: str, survivor_uuid: str, merge_op_id: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """After an ENTITY_MERGE commits, reconcile scalar state onto the survivor. Order matters:
        (1) REBIND the absorbed entity's assertions onto the survivor, journaled per merge_op_id
        (event-log rebinding, not key rewrite, so a shared slot can't collide on a View key); (2)
        RETIRE every scalar View still keyed on the absorbed (now-deleted) entity; (3) REBUILD the
        survivor's Views (the fold resolves overlapping slots by latest anchor). Only after ALL
        THREE succeed is a :ScalarReconcile receipt written — so a crash between rebind and rebuild
        (which leaves no dead subject_uuid for the orphan scan) is still found by the repair pass as
        a committed merge WITHOUT a receipt. Idempotent.

        REBIND FIRST (fence-closed rule P): `rebind_assertions` refuses — with NO write at all — while
        any namespace it would touch is under an erasure fence (`AssertionRebindFenced`). It runs
        BEFORE the retire loops so a refusal retires no View either: the retire calls
        (`list_scalar_state_views`/`list_scalar_history_views`/`retire_*`) key on the VIEW's own
        `view_subject_uuid`, never on an assertion's subject_uuid, so they still find the absorbed
        Views after the rebind. A failure AFTER the rebind leaves the op without a completed receipt
        even if it had one: the rebind sets it back to pending in the same write. On refusal the exception propagates out of
        `handle_merge` and NO :ScalarReconcile receipt is written."""
        return self._merge_like_reconcile(
            absorbed_uuid=absorbed_uuid, survivor_uuid=survivor_uuid, merge_op_id=merge_op_id,
            namespace=namespace, operation_kind="ENTITY_MERGE", audit_name="merge",
        )

    def handle_split(
        self, *, original_uuid: str, new_uuid: str, split_op_id: str,
        source_keys: list[str], namespace: str | None = None,
    ) -> dict[str, Any]:
        """After an ENTITY_SPLIT commits, reconcile scalar state onto original + new. Rebind ONLY the
        split's source-keyed claims onto N (only while N still carries split_op_id), then read the
        claim state: a missing target writes no receipt and rebuilds nothing. Otherwise rebuild both
        entities and write the ENTITY_SPLIT receipt LAST, only when every enabled projection completed
        and no claim is stranded on another subject without this split's rebind evidence."""
        rebound = self._assertions.rebind_split_assertions(
            original_uuid=original_uuid, new_uuid=new_uuid, split_op_id=split_op_id,
            source_keys=source_keys, namespace=namespace)
        state = self._assertions.split_claim_state(
            original_uuid=original_uuid, new_uuid=new_uuid, split_op_id=split_op_id,
            source_keys=source_keys, namespace=namespace)
        if not state.get("target_present"):
            _audit.audit(
                "split", "target_missing", namespace=namespace, subject_uuid=original_uuid,
                details={"original_uuid": original_uuid, "new_uuid": new_uuid,
                         "split_op_id": split_op_id, "rebound": rebound["rebound"],
                         "stranded": int(state.get("stranded") or 0)},
            )
            return {
                "status": "target_missing", "original_uuid": original_uuid,
                "new_uuid": new_uuid, "split_op_id": split_op_id,
                "rebound": rebound["rebound"], "stranded": int(state.get("stranded") or 0),
            }
        rebuilt: dict[str, Any] = {}
        for uuid in (original_uuid, new_uuid):
            rebuilt[uuid] = self.rebuild_scalar_projections(
                uuid, namespace=namespace, history_enabled=self._scalar_history_enabled)
        complete = all(_projection_complete(r) for r in rebuilt.values())
        stranded = int(state.get("stranded") or 0)
        ok = complete and stranded == 0
        if ok:
            self._assertions.record_reconcile_receipt(
                operation_id=split_op_id, operation_kind="ENTITY_SPLIT", namespace=namespace)
        else:
            logger.warning(
                "split reconciliation for %s: projections complete=%s stranded=%d; receipt withheld for retry",
                split_op_id, complete, stranded)
        _audit.audit(
            "split", "reconciled" if ok else "partial",
            namespace=namespace, subject_uuid=original_uuid,
            details={"original_uuid": original_uuid, "new_uuid": new_uuid,
                     "split_op_id": split_op_id, "rebound": rebound["rebound"],
                     "stranded": stranded, "history_errored": not complete},
        )
        return {
            "status": "complete" if ok else "partial",
            "original_uuid": original_uuid, "new_uuid": new_uuid,
            "split_op_id": split_op_id, "rebound": rebound["rebound"],
            "stranded": stranded,
            "original_rebuild": rebuilt[original_uuid],
            "new_rebuild": rebuilt[new_uuid],
            "history_errored": not complete,
        }

    def handle_split_undo(
        self, *, original_uuid: str, new_uuid: str, split_op_id: str, undo_op_id: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Undo of an ENTITY_SPLIT: handle_merge's steps with absorbed=N, survivor=O, op=U and kind
        ENTITY_SPLIT_UNDO. Never calls restore_rebound_assertions (it would move a claim whatever
        its current owner is); rebind_assertions only moves claims still owned by N back to O."""
        return self._merge_like_reconcile(
            absorbed_uuid=new_uuid, survivor_uuid=original_uuid, merge_op_id=undo_op_id,
            namespace=namespace, operation_kind="ENTITY_SPLIT_UNDO", audit_name="split_undo",
            extra_details={"split_op_id": split_op_id},
        )

    def _merge_like_reconcile(
        self, *, absorbed_uuid: str, survivor_uuid: str, merge_op_id: str,
        namespace: str | None, operation_kind: str, audit_name: str,
        extra_details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Shared merge/undo reconciliation: rebind, retire absorbed Views, rebuild survivor, then
        write the operation-kind receipt last. `audit_name` labels logs and audit rows."""
        if operation_kind == "ENTITY_MERGE":
            rebound = self._assertions.rebind_assertions(
                absorbed_uuid=absorbed_uuid, survivor_uuid=survivor_uuid, merge_op_id=merge_op_id,
                namespace=namespace)
        else:
            rebound = self._assertions.rebind_assertions(
                absorbed_uuid=absorbed_uuid, survivor_uuid=survivor_uuid, merge_op_id=merge_op_id,
                namespace=namespace, operation_kind=operation_kind)
        retired_absorbed: list[str] = []
        for view in self._views.list_scalar_state_views(subject_uuid=absorbed_uuid, namespace=namespace):
            if self._views.retire_scalar_state(view_key=str(view.get("view_key"))):
                retired_absorbed.append(str(view.get("view_key")))
        # Retire absorbed entity's scalar_history Views too (stale current history on a dead entity).
        retired_history: list[str] = []
        if hasattr(self._views, "list_scalar_history_views"):
            for view in self._views.list_scalar_history_views(
                    subject_uuid=absorbed_uuid, namespace=namespace):
                if self._views.retire_scalar_history(view_key=str(view.get("view_key"))):
                    retired_history.append(str(view.get("view_key")))
        # A rebuild covers one namespace. With none given the rebind moved assertions of every
        # namespace, so rebuild each one it touched; the receipt waits for all of them.
        affected = [namespace] if namespace is not None else _canonical_namespaces(
            self._assertions.namespaces_for_operation(
                merge_op_id=merge_op_id, absorbed_uuid=absorbed_uuid))
        rebuild = self._rebuild_each(survivor_uuid, affected)
        # Receipt is the LAST step: its presence means every stage completed. Keyed by the merge's
        # OWN op_id + ENTITY_MERGE, so the repair pass can find a committed merge without one.
        # NAMESPACE-KEYED receipt (C.4.4): this reconciliation covered exactly ONE silo, so its proof
        # of completion is scoped to that silo. A global receipt would let a tenant-A success certify a
        # tenant-B failure of the same op and permanently mask tenant-B's missing View.
        # Do NOT record the receipt if history rebuild errored — leave receiptless for scheduler retry.
        history_errored = not _projection_complete(rebuild)
        if not history_errored:
            self._assertions.record_reconcile_receipt(
                operation_id=merge_op_id, operation_kind=operation_kind, namespace=namespace)
        else:
            logger.warning(
                f"{audit_name} reconciliation for %s: history rebuild failed; receipt withheld for retry",
                merge_op_id)
        details: dict[str, Any] = {
            "absorbed_uuid": absorbed_uuid, "merge_op_id": merge_op_id,
            "retired_absorbed": len(retired_absorbed),
            "retired_history": len(retired_history),
            "rebound": rebound["rebound"],
            "history_errored": history_errored,
        }
        if extra_details:
            details.update(extra_details)
        _audit.audit(
            audit_name, "reconciled" if not history_errored else "partial",
            namespace=namespace, subject_uuid=survivor_uuid,
            details=details,
        )
        return {
            "absorbed_uuid": absorbed_uuid, "survivor_uuid": survivor_uuid,
            "merge_op_id": merge_op_id,
            "retired_absorbed": len(retired_absorbed),
            "retired_history": len(retired_history),
            "rebound": rebound["rebound"],
            "survivor_rebuild": rebuild,
            "history_errored": history_errored,
        }

    def handle_unmerge(
        self, *, survivor_uuid: str, absorbed_uuid: str, merge_op_id: str,
        unmerge_op_id: str, namespace: str | None = None,
    ) -> dict[str, Any]:
        """Inverse of `handle_merge`, scoped to the SAME merge_op_id whose rebind this reverses: move
        exactly that op's rebound assertions back to their recorded owners, then rebuild every
        affected entity. In a chain A->B->C, unmerging op2 (C->B) returns op2's assertions (A-origin
        AND B-native) to B; a later unmerge of op1 (B->A) returns only op1's (A-origin) to A. The
        receipt is keyed by the UNMERGE's OWN op_id + ENTITY_UNMERGE (the forward merge is marked
        REVERSED, so a merge-only scan would never revisit it — blocker 3). Idempotent.

        INTENT BEFORE RESTORE: `restore_rebound_assertions` deletes the forward op's :AssertionRebind
        records, which are otherwise the only durable carrier of this unmerge's namespace. Writing the
        pending marker FIRST means a restore-succeeded/rebuild-failed crash still leaves discoverable
        namespace evidence, so the retry finds the receiptless unmerge instead of skipping it forever.
        Namespace evidence must never be consumed before the namespace-keyed receipt is complete.

        With no namespace, every namespace the unmerge touches gets its own pending marker before
        the restore, so a retry after a refused rebuild still finds all of them; all their receipts
        are written together. Raises `CopyFenced`, before the restore, when one lists an erase.

        The restore itself also refuses on every path, scoped or not: `AssertionRebindFenced`, with
        nothing moved, when a namespace it would touch is closed or unlocked. No receipt is written."""
        affected: list[str | None] = [namespace]
        extra: list[str] = []
        if namespace is None:
            # Read before the restore, which deletes the records that name the namespaces.
            found = _canonical_namespaces(self._assertions.namespaces_for_unmerge(
                unmerge_op_id=unmerge_op_id, merge_op_id=merge_op_id))
            for ns in found:
                if self._views.read_gate_fence(ns).erasing_ops:
                    raise CopyFenced("erasing_ops")
            affected = list(found)
            extra = [ns for ns in found if ns != DEFAULT_NAMESPACE]
        for marker in (namespace, *extra):
            self._assertions.record_reconcile_intent(
                operation_id=unmerge_op_id, operation_kind="ENTITY_UNMERGE",
                merge_op_id=merge_op_id, namespace=marker)
        restored = self._assertions.restore_rebound_assertions(
            merge_op_id=merge_op_id, namespace=namespace)
        rebuilt: dict[str, Any] = {}
        history_errored = False
        for uuid in {survivor_uuid, absorbed_uuid, *restored.get("from_uuids", [])}:
            r = self._rebuild_each(uuid, affected)
            rebuilt[uuid] = r
            if not _projection_complete(r):
                history_errored = True
        # Do NOT record the receipt if any entity's history rebuild errored — leave receiptless
        # for scheduler retry (state rebuilds are idempotent).
        if not history_errored:
            for marker in (*extra, namespace):
                self._assertions.record_reconcile_receipt(
                    operation_id=unmerge_op_id, operation_kind="ENTITY_UNMERGE",
                    merge_op_id=merge_op_id, namespace=marker)
        else:
            logger.warning(
                "unmerge reconciliation for %s: history rebuild failed on one or more entities; "
                "receipt withheld for retry", unmerge_op_id)
        _audit.audit(
            "unmerge", "reconciled" if not history_errored else "partial",
            namespace=namespace, subject_uuid=survivor_uuid,
            details={"absorbed_uuid": absorbed_uuid, "merge_op_id": merge_op_id,
                     "unmerge_op_id": unmerge_op_id, "restored": restored["restored"],
                     "rebuilt_uuids": sorted(rebuilt.keys()),
                     "history_errored": history_errored},
        )
        return {
            "survivor_uuid": survivor_uuid, "absorbed_uuid": absorbed_uuid,
            "merge_op_id": merge_op_id, "unmerge_op_id": unmerge_op_id,
            "restored": restored["restored"], "rebuilt": {u: r for u, r in rebuilt.items()},
            "history_errored": history_errored,
        }

    def _rebuild_each(self, subject_uuid: str, namespaces: list[str | None]) -> dict[str, Any]:
        """Rebuild one subject's projections in each namespace. One namespace gives its result
        unchanged; several give ``{"complete", "by_namespace"}``."""
        results = {
            ns: self.rebuild_scalar_projections(
                subject_uuid, namespace=ns, history_enabled=self._scalar_history_enabled)
            for ns in namespaces
        }
        if len(results) == 1:
            return next(iter(results.values()))
        return {
            "complete": all(_projection_complete(r) for r in results.values()),
            "by_namespace": results,
        }
