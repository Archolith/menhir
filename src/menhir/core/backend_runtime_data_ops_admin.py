"""Namespace/memory administration, flagging, and erasure delegates.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from .request_context import get_request_session
from .tenancy import pinned_namespace, require_own_object
from .backend_shared import _to_jsonable


class NamespaceMemoryAdminMixin:
    """Namespace/memory administration, flagging, and erasure delegates."""

    @staticmethod
    def _require_build_namespace(namespace: str | None, op: str) -> str:
        ns = (namespace or "").strip()
        if not ns:
            raise ValueError(f"{op} requires a non-empty namespace")
        return ns

    async def fetch_namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        ns = self._require_build_namespace(namespace, "fetch_namespace_build_counts")
        result = await self._off_loop(
            self.built.graph_adapter.fetch_namespace_build_counts,
            ns,
            submitted_epoch_millis,
            sections,
        )
        return _to_jsonable(result)

    async def list_failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        ns = self._require_build_namespace(namespace, "list_failed_evidence_projections")
        result = await self._off_loop(
            self.built.graph_adapter.list_failed_evidence_projections, ns
        )
        return _to_jsonable(result)

    async def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        ns = self._require_build_namespace(namespace, "promote_namespace_scope")
        # Same default-silo refusal as delete_namespace.
        if ns == DEFAULT_NAMESPACE:
            raise ValueError(f"refusing to promote the default/shared namespace: {namespace!r}.")
        # The namespace is a mutation target: a pinned caller naming another silo is refused.
        pin = pinned_namespace()
        if pin and ns != pin:
            raise PermissionError(
                f"Refused: this client is pinned to namespace {pin!r} and cannot promote "
                f"namespace {ns!r}."
            )
        result = await self._off_loop(self.built.graph_adapter.promote_namespace_scope, ns)
        return _to_jsonable(result)

    async def reset_namespace(self, namespace: str, *, force: bool = False) -> dict[str, Any]:
        ns = self._require_build_namespace(namespace, "reset_namespace")
        # The namespace delete (default refusal, pin check, max_nodes gate unless force), journaled
        # as a reset, then the :TurnEvidence purge it does not cover. ``_delete_namespace`` lives on
        # NamespaceDeleteMixin (same composed provider).
        from menhir.domain.erasure import own_erase_id

        deleted = await self._delete_namespace(  # type: ignore[attr-defined]
            ns, force=force, reset=True
        )
        turn_evidence_deleted = await self._off_loop(
            self.built.graph_adapter.purge_turn_evidence, ns
        )
        op_id = own_erase_id(deleted)
        return {
            "namespace": ns,
            "nodes_deleted": int(deleted.get("deleted", 0) or 0),
            "turn_evidence_deleted": int(turn_evidence_deleted),
            **({"op_id": op_id} if op_id is not None else {}),
        }

    async def _require_own_memory(self, node_uuid: str) -> None:
        """Refuse a pinned caller that named another silo's memory node.

        THE reason this lives at the backend boundary rather than in each caller: these methods
        are reached from at least four places -- MCP tools, named REST routes
        (`DELETE /api/memory/{uuid}`, `/flag`, `/unflag`), the generic dispatch at
        `/api/internal/backend/{operation}`, and the CLI. Guarding them per-caller has been
        tried four times in this cluster and each fix exempted the surface added next.

        The pin is read from the request context, not taken as a parameter. A parameter is
        something a caller can forget to pass, and a caller that forgets is exactly the caller
        this defends against.

        `fetch_memory_by_uuid` is the lookup because it matches `:Entity` OR `:Episodic` and
        already accepts a namespace -- the same call `delete_memory`'s MCP guard uses, so the
        two surfaces cannot disagree about what ownership means.
        """
        await require_own_object(
            uuid=node_uuid,
            lookup=lambda uuid, **kw: self.fetch_memory_by_uuid(uuid, **kw),
            label="memory",
        )

    async def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        await self._require_own_memory(node_uuid)
        kwargs: dict[str, Any] = {}
        if bootstrap_scope is not None:
            kwargs["bootstrap_scope"] = bootstrap_scope
        if pin_priority is not None:
            kwargs["pin_priority"] = pin_priority
        return bool(
            await self._off_loop(self.built.graph_adapter.flag_memory, node_uuid, **kwargs)
        )

    async def unflag_memory(self, node_uuid: str) -> bool:
        await self._require_own_memory(node_uuid)
        return bool(
            await self._off_loop(self.built.graph_adapter.unflag_memory, node_uuid)
        )

    async def promote_memory(self, node_uuid: str) -> bool:
        await self._require_own_memory(node_uuid)
        return bool(
            await self._off_loop(self.built.graph_adapter.promote_memory, node_uuid)
        )

    async def retire_memory(self, node_uuid: str, reason: str = "") -> dict[str, Any]:
        await self._require_own_memory(node_uuid)
        session = get_request_session()
        return dict(
            await self._off_loop(
                self.built.graph_adapter.retire_memory,
                node_uuid,
                reason=reason,
                retired_by=(session.client_name if session is not None else "") or "",
            )
        )

    async def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        await self._require_own_memory(node_uuid)
        return dict(await self._off_loop(self.built.graph_adapter.restore_memory, node_uuid))

    def _erasure(self) -> Any:
        """The erasure saga, built once per provider and cached.

        Cached because constructing it re-runs the sidecar schema check; the coordinator itself
        holds no per-request state.
        """
        existing = getattr(self, "_erasure_coordinator", None)
        if existing is None:
            from menhir.services.erasure_coordinator import ErasureCoordinator

            existing = ErasureCoordinator(graph_adapter=self.built.graph_adapter)
            self._erasure_coordinator = existing
        return existing

    async def delete_memory(self, node_uuid: str) -> bool:
        """Erase a memory: the graph node AND every sidecar row addressable to it (CF-165).

        This used to be a graph-only DETACH DELETE, which left the node's verbatim prior content
        readable in the SQLite sidecar. It now runs the durable erasure saga instead.

        Two behaviour changes worth knowing. It returns True when sidecar content was erased even
        if the graph node was already absent -- an absorbed merge participant is removed from the
        graph while its recovery snapshot survives, so that case is a real erasure, not a
        "not found". And it is journaled, so a crash mid-erasure is resumed rather than leaving
        content behind.

        The return type stays ``bool`` deliberately: widening it would break this method's
        Protocol, its HTTP client, and every MCP caller. The saga distinguishes
        ``graph_already_absent`` from ``nothing_to_erase`` internally, but callers currently
        cannot see which -- recorded as a known gap rather than smuggled through this signature.
        """
        from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS
        from menhir.services.erasure_resend import NAMESPACE_ERASE_UNFINISHED, raise_if_refused

        # No guard here: this delegates to erase_memory, which carries it. A second call would
        # double the lookups and, worse, invite the two to drift apart.
        outcome = await self.erase_memory(node_uuid)
        # False reads as "not found" to callers, and this memory may well exist.
        if outcome.get("reason") == NAMESPACE_ERASE_UNFINISHED:
            raise_if_refused(outcome)
        # Allowlist, not "anything except nothing_to_erase". That predicate answered True for
        # every reason it did not know about, so a failed PREPARE and a quarantined
        # residual-content outcome both reported the memory as deleted, and each reason added
        # later inherited the same default. Unknown reasons now read as failure.
        return outcome.get("reason") in DELETION_SUCCEEDED_REASONS

    async def erase_memory(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, Any]:
        """Erase a memory and report which outcome occurred (CF-165).

        The richer sibling of delete_memory. ``graph_already_absent`` is the case a bool
        cannot express: the node was gone from the graph, but sidecar content WAS erased --
        which is what a merge leaves behind for its absorbed participant.

        The pin, else the caller's namespace, bounds the cleanup when the target is absent
        everywhere: the ownership guard lets an absent uuid through (review F4).
        """
        from menhir.domain.erase_target import INVALID_TARGET, normalize_erase_target

        # Strict canonical-uuid gate, before any lookup, PREPARE or sidecar purge: the scrubs
        # downstream match by value, so a short id would match unrelated content.
        target = normalize_erase_target(node_uuid)
        if target is None:
            return {"reason": INVALID_TARGET, "purged": {}}
        await self._require_own_memory(target)
        scope = pinned_namespace() or (normalize_namespace(namespace) if namespace is not None else None)
        from menhir.services.erasure_ended_mark import reporting_unfinished

        with reporting_unfinished():
            outcome = await self._off_loop(
                self._erasure().erase_memory, target, caller_namespace=scope
            )
        return dict(outcome or {})
