"""Whole-namespace deletion and pending-episode enqueue.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

import logging
from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, namespace_to_group_id
from menhir.services.unattributed_undo import unattributed_undo_notes
from .tenancy import pinned_namespace

logger = logging.getLogger("menhir.core.backend_runtime_data_ops")


def _residual_content_message(op_id: str) -> str:
    """Fixed text for an erase that left content behind; residual table names stay in the log."""
    return (
        f"Erase {op_id} left content behind after the purge and is quarantined waiting for an "
        f"operator. Run `menhir saga complete-erasure {op_id} --by NAME` to see the plan, and "
        f"add `--apply` to finish it."
    )


class NamespaceDeleteMixin:
    """Whole-namespace deletion and pending-episode enqueue."""

    async def delete_namespace(
        self,
        namespace: str,
        *,
        max_nodes: int = 200,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete all memory in a namespace silo. Refuses the default/shared namespace.

        Safety gate: counts nodes first. If the count exceeds `max_nodes`, refuses
        (ValueError, reporting the actual count) unless `force=True`. `dry_run=True`
        only reports the count/would-delete decision -- no deletion, regardless of
        `force`. This is a blast-radius guard, not a backup -- deletion is still
        irreversible once it proceeds.
        """
        # No mode parameter here: backend dispatch forwards a caller's arguments, so this method
        # always erases and only ``reset_namespace`` reaches the reset mode (ADR 0028 decision 5).
        return await self._delete_namespace(
            namespace, max_nodes=max_nodes, force=force, dry_run=dry_run, reset=False
        )

    async def _delete_namespace(
        self,
        namespace: str,
        *,
        max_nodes: int = 200,
        force: bool = False,
        dry_run: bool = False,
        reset: bool,
    ) -> dict[str, Any]:
        """The body of ``delete_namespace``; ``reset`` sets the mode the erase is journaled with."""
        # Permanent (#476): the default silo shares graphiti group '' with the structure graph and
        # artifacts, so it is removed by id instead. Stripped first so ' default ' is refused too.
        if not namespace or not namespace.strip() or namespace.strip() == DEFAULT_NAMESPACE:
            raise ValueError(
                f"refusing to delete the default/shared namespace: {namespace!r}. Delete its "
                "records by id instead: list_namespace_memories, then delete_memories."
            )

        # A pinned caller may only tear down its OWN silo. This is the one operation where the
        # namespace is the target rather than a filter, so the pin cannot be "applied" to it in
        # the usual sense -- injecting the pin would silently retarget the deletion at the
        # caller's own namespace, destroying real data on what the caller believes is a
        # different request. Refused, loudly, instead.
        #
        # At the backend boundary because `DELETE /api/namespace/{namespace}` takes the target
        # from the URL path and never consulted the pin at all.
        pin = pinned_namespace()
        if pin and namespace.strip() != pin:
            raise PermissionError(
                f"Refused: this client is pinned to namespace {pin!r} and cannot delete "
                f"namespace {namespace.strip()!r}."
            )
        # Refused, not trimmed (#1548): the count below would use the padded name and find nothing,
        # while the erase trims the group id, so the real namespace was deleted past max_nodes.
        if namespace != namespace.strip():
            raise ValueError(
                f"refusing to delete namespace {namespace!r}: it has surrounding whitespace, and "
                f"namespaces are matched exactly. Did you mean {namespace.strip()!r}?"
            )
        group_id = namespace_to_group_id(namespace)
        if group_id == "":
            raise ValueError("refusing to delete the default graphiti group")

        node_count = await self._off_loop(
            self.built.graph_adapter.count_namespace, group_id, namespace=namespace
        )
        would_delete = force or node_count <= max_nodes
        # Reporting only: a failed breakdown must never block or fail the erase itself.
        by_label: dict | None = None
        count_by_label = getattr(self.built.graph_adapter, "count_namespace_by_label", None)
        if callable(count_by_label):
            try:
                by_label = await self._off_loop(count_by_label, group_id, namespace=namespace)
            except Exception:
                logger.warning("delete_namespace by_label count failed", exc_info=True)

        if dry_run:
            not_covered = [
                "structure graph (shared group, not namespace-scoped)",
                "default namespace (refused, never erased by this tool)",
            ]
            not_covered += await self._off_loop(
                unattributed_undo_notes, self.built.graph_adapter
            )
            return {
                "namespace": namespace,
                "node_count": int(node_count),
                "by_label": dict(by_label or {}),
                "not_covered": not_covered,
                "max_nodes": max_nodes,
                "would_delete": bool(would_delete),
                "dry_run": True,
            }

        if not would_delete:
            raise ValueError(
                f"namespace {namespace!r} has {node_count} nodes, exceeding the safety "
                f"limit of {max_nodes}; pass force=true to delete anyway, or dry_run=true "
                f"to inspect the count first without deleting anything"
            )

        # Erasure, not a bare graph delete: the namespace's members are captured before the
        # partition is destroyed, then their sidecar content is purged too. The blast-radius gate
        # above is unchanged and still runs first.
        from menhir.services.erasure_ended_mark import reporting_unfinished

        with reporting_unfinished():
            outcome = await self._off_loop(
                self._erasure().erase_namespace,
                group_id,
                namespace=namespace,
                reset=reset,
            )
        # An abstain must not reduce to ``deleted: 0``. That is the same "failed read reads as
        # an empty set" conflation the coordinator now refuses, one layer up: the response shape
        # below cannot express "did not run", so an operator would see a namespace reported as
        # empty when in fact this erase abstained. Raise instead; retrying once the graph is
        # reachable is safe.
        from menhir.domain.erasure import own_erase_id
        from menhir.services.erasure_coordinator import (
            ERASED,
            GRAPH_ALREADY_ABSENT,
            MEMBERSHIP_CAPTURE_FAILED,
            RESIDUAL_CONTENT,
        )
        from menhir.services.erasure_ended_mark import ErasureUnfinishedError
        from menhir.services.erasure_resend import raise_if_refused

        reason = outcome.get("reason")
        # Raised, not returned: a reset must not go on to purge turn evidence.
        raise_if_refused(outcome)
        if reason == MEMBERSHIP_CAPTURE_FAILED:
            raise RuntimeError(
                f"erasure of namespace {namespace!r} abstained: its membership could not be "
                f"enumerated. Retry when the graph is reachable."
            )
        if reason == RESIDUAL_CONTENT:
            # The purge did not cover what it claimed and the saga is quarantined for review.
            # Returning a row count here would report a quarantined operation as a completed
            # deletion, which is the failure mode this whole finding is about. The caller gets a
            # typed failure naming the op; the residual table names go to the log only.
            logger.error(
                "erasure %s for namespace %s left residual content after the purge: residual=%s",
                outcome.get("op_id"),
                namespace,
                outcome.get("residual"),
            )
            raise ErasureUnfinishedError(
                _residual_content_message(own_erase_id(outcome) or "unknown")
            )

        unaddressable = outcome.get("unaddressable") or []
        not_covered = list(outcome.get("not_covered") or [])
        not_covered += await self._off_loop(
            unattributed_undo_notes, self.built.graph_adapter
        )
        if unaddressable or not_covered:
            logger.warning(
                "erasure %s for namespace %s did not remove everything: unaddressable=%s "
                "not_covered=%s",
                outcome.get("op_id"),
                namespace,
                sorted(unaddressable),
                sorted(not_covered),
            )
        logger.info(
            "erasure %s for namespace %s: reason=%s purged=%s",
            outcome.get("op_id"),
            namespace,
            reason,
            outcome.get("purged"),
        )
        # The response now carries completeness. The previous shape was justified on the grounds
        # that a documented contract is not the place to smuggle new fields -- true while the
        # extra detail was merely diagnostic, and false now: whether the erasure actually removed
        # everything is not a detail about the answer, it IS the answer. Flattening it meant the
        # coordinator's "I could not cover this content class" was computed, logged, and then
        # discarded one layer below the operator who needed it.
        own_op_id = own_erase_id(outcome)
        return {
            "namespace": namespace,
            "deleted": int(outcome.get("graph_deleted") or 0),
            "by_label": dict(by_label or {}),
            "reason": reason,
            # False whenever a content class was left behind, whether because nothing can ever
            # address it or because THIS operation could not derive its subjects.
            "complete": bool(
                reason in (ERASED, GRAPH_ALREADY_ABSENT)
                and not unaddressable
                and not not_covered
            ),
            "unaddressable": sorted(unaddressable),
            "not_covered": sorted(not_covered),
            # Fixed codes for why the erase is incomplete. ``complete`` is the field to check: an
            # empty list does not prove the erase was complete.
            "incomplete_reasons": list(outcome.get("incomplete_reasons") or []),
            **({"op_id": own_op_id} if own_op_id is not None else {}),
        }

    async def enqueue_pending_episode(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> bool:
        # ``_episode_in_scope`` lives on RuntimeProviderAdminOpsMixin (same composed provider).
        if not await self._episode_in_scope(episode_uuid, namespace):  # type: ignore[attr-defined]
            return False
        return bool(
            await self.built.ingest_service.enqueue_pending_episode(episode_uuid)
        )
