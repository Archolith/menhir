"""Operation methods for the in-process backend adapter."""

from __future__ import annotations

import logging
from typing import Any

from menhir.domain.namespace import DEFAULT_NAMESPACE, namespace_to_group_id
from menhir.domain.recall import normalize_source_memory_sources, parse_query_preset
from menhir.domain.session import new_session
from menhir.infrastructure.text_io import read_text_utf8
from menhir.services.project_ingest import build_project_narrative

from .request_context import get_request_session, get_request_tier
from .tenancy import pinned_namespace, require_own_object
from .backend_shared import (
    _project_scan_from_dict,
    _push_background_error,
    _to_jsonable,
)

logger = logging.getLogger(__name__)


class RuntimeProviderDataOpsMixin:
    """Read/ingest/structure operations for the in-process backend adapter."""

    async def queue_episode(
        self,
        text: str,
        *,
        user_id: str,
        session_id: str,
        source: str = "mcp",
        diff: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        occurred_at: str | None = None,
        turn_evidence_uuid: str | None = None,
        user_statement: str | None = None,
        role: str | None = None,
        idempotency_key: str | None = None,
        store_only: bool = False,
    ) -> dict[str, Any]:
        session = new_session(user_id, session_id=session_id)
        queue_kwargs: dict[str, Any] = {
            "diff": diff,
            "flagged": flagged,
            "namespace": namespace,
            "occurred_at": occurred_at,
            "turn_evidence_uuid": turn_evidence_uuid,
        }
        if (user_statement or "").strip():
            queue_kwargs["user_statement"] = user_statement
        if role is not None:
            queue_kwargs["role"] = role
        if idempotency_key is not None:
            queue_kwargs["idempotency_key"] = idempotency_key
        if bootstrap_scope is not None:
            queue_kwargs["bootstrap_scope"] = bootstrap_scope
        if store_only:
            queue_kwargs["store_only"] = True
        result = await self.built.ingest_service.queue_episode_for_enrichment(
            text, session, source, **queue_kwargs
        )
        return _to_jsonable(result)

    async def record_turn_evidence(
        self,
        text: str,
        *,
        role: str = "user",
        declarant: str | None = None,
        session_id: str | None = None,
        occurred_at: str | None = None,
        namespace: str | None = None,
        source_kind: str = "unknown",
        source_id: str | None = None,
        source_client: str | None = None,
        hook_version: str | None = None,
        cwd: str | None = None,
        transcript_path: str | None = None,
        triage_reason: list[str] | None = None,
        triage_version: str | None = None,
        metadata: dict[str, Any] | None = None,
        turn_key: str | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        # Same adapter call as POST /api/turn-evidence; the repository validates text and role.
        # Over /api/internal/backend the dispatch forces a pinned client's namespace first.
        result = await self._off_loop(
            self.built.graph_adapter.record_turn_evidence,
            text=(text or "").strip(),
            role=role,
            declarant=declarant,
            session_id=session_id,
            occurred_at=occurred_at,
            namespace=namespace,
            source_kind=source_kind,
            source_id=source_id,
            source_client=source_client,
            hook_version=hook_version,
            cwd=cwd,
            transcript_path=transcript_path,
            triage_reason=triage_reason,
            triage_version=triage_version,
            metadata=metadata,
            turn_key=turn_key,
            prompt_id=prompt_id,
        )
        return _to_jsonable(result)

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
        # Mirrors phase3_reset_impl: delete_namespace (default refusal, pin check, max_nodes gate
        # unless force), then the :TurnEvidence purge it does not cover.
        deleted = await self.delete_namespace(namespace=ns, force=force)
        turn_evidence_deleted = await self._off_loop(
            self.built.graph_adapter.purge_turn_evidence, ns
        )
        return {
            "namespace": ns,
            "nodes_deleted": int(deleted.get("deleted", 0) or 0),
            "turn_evidence_deleted": int(turn_evidence_deleted),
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

        # No guard here: this delegates to erase_memory, which carries it. A second call would
        # double the lookups and, worse, invite the two to drift apart.
        outcome = await self.erase_memory(node_uuid)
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
        scope = pinned_namespace() or (namespace or "").strip() or None
        outcome = await self._off_loop(
            self._erasure().erase_memory, target, caller_namespace=scope
        )
        return dict(outcome or {})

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
            return {
                "namespace": namespace,
                "node_count": int(node_count),
                "by_label": dict(by_label or {}),
                "not_covered": [
                    "structure graph (shared group, not namespace-scoped)",
                    "default namespace (refused, never erased by this tool)",
                ],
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
        outcome = await self._off_loop(
            self._erasure().erase_namespace, group_id, namespace=namespace
        )
        # An abstain must not reduce to ``deleted: 0``. That is the same "failed read reads as
        # an empty set" conflation the coordinator now refuses, one layer up: the response shape
        # below cannot express "did not run", so an operator would see a namespace reported as
        # empty when in fact nothing was attempted. Raise instead -- the erasure touched nothing,
        # so retrying once the graph is reachable is safe.
        from menhir.services.erasure_coordinator import (
            ERASED,
            GRAPH_ALREADY_ABSENT,
            MEMBERSHIP_CAPTURE_FAILED,
            RESIDUAL_CONTENT,
        )

        reason = outcome.get("reason")
        if reason == MEMBERSHIP_CAPTURE_FAILED:
            raise RuntimeError(
                f"erasure of namespace {namespace!r} abstained: its membership could not be "
                f"enumerated, so nothing was deleted. Retry when the graph is reachable."
            )
        if reason == RESIDUAL_CONTENT:
            # The purge did not cover what it claimed and the saga is quarantined for review.
            # Returning a row count here would report a quarantined operation as a completed
            # deletion, which is the failure mode this whole finding is about.
            raise RuntimeError(
                f"erasure of namespace {namespace!r} left residual content after the purge and "
                f"has been quarantined for review (op_id={outcome.get('op_id')}); "
                f"residual={outcome.get('residual')}"
            )

        unaddressable = outcome.get("unaddressable") or []
        not_covered = outcome.get("not_covered") or []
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
        }

    async def enqueue_pending_episode(self, episode_uuid: str) -> bool:
        return bool(
            await self.built.ingest_service.enqueue_pending_episode(episode_uuid)
        )

    async def recall(
        self,
        query: str,
        *,
        preset: str = "knowledge",
        limit: int = 10,
        limit_is_explicit: bool = False,
        include_session: bool = False,
        include_superseded: bool = False,
        wait_for_pending: bool = False,
        file_context: str | None = None,
        file_context_project: str | None = None,
        namespace: str | None = None,
        include_invalidated: bool = False,
        trace: bool = False,
        source_memory_limit: int | None = None,
        counted_verdict_limit: int | None = None,
        include_warden_status: bool = False,
        source_memory_sources: list[str] | None = None,
    ) -> dict[str, Any]:
        # Map the env-driven frontier portions into the recall call. With no
        # MENHIR_FRONTIER_* set this is all-off -> today's ScoringService path; trace is
        # driven by the shadow flag so the observe-only pass becomes reachable in prod.
        # Defensive: a settings object without the frontier surface (older stubs) falls
        # back to default tuning (all portions off) so recall behaves exactly as before.
        settings = getattr(self.built, "settings", None)
        tuning = settings.retrieval_tuning() if hasattr(settings, "retrieval_tuning") else None
        trace = trace or bool(getattr(settings, "frontier_shadow", False))
        # Only thread the frontier params when there is config to pass, so the call shape
        # is unchanged (and older recall stubs keep working) when no portion is enabled.
        frontier_kwargs: dict[str, Any] = {}
        if limit_is_explicit:
            frontier_kwargs["limit_is_explicit"] = True
        if tuning is not None:
            frontier_kwargs["tuning"] = tuning
        if trace:
            frontier_kwargs["trace"] = trace
        if include_warden_status:
            frontier_kwargs["include_warden_status"] = True
        if source_memory_limit is not None:
            frontier_kwargs["source_memory_limit"] = int(source_memory_limit)
        if counted_verdict_limit is not None:
            frontier_kwargs["counted_verdict_limit"] = int(counted_verdict_limit)
        if source_memory_sources is not None:
            # The internal backend route skips RecallRequest, so validate here too.
            frontier_kwargs["source_memory_sources"] = normalize_source_memory_sources(
                source_memory_sources
            )
        result = await self.built.recall_service.recall(
            query,
            preset=parse_query_preset(preset),
            limit=limit,
            include_session=include_session,
            session_id=self._effective_session_id(),
            include_superseded=include_superseded,
            wait_for_pending=wait_for_pending,
            file_context=file_context,
            file_context_project=file_context_project,
            namespace=namespace,
            include_invalidated=include_invalidated,
            **frontier_kwargs,
        )
        payload = _to_jsonable(result)
        # 7.J flag-off wire compatibility: RecallResult carries optional structured layers
        # internally, but disabled/no-verdict responses retain the historical JSON shape.
        if not include_warden_status or payload.get("warden_status") is None:
            payload.pop("warden_status", None)
        if payload.get("warden_notice") is None:
            payload.pop("warden_notice", None)
        if payload.get("authority_layer") is None:
            payload.pop("authority_layer", None)
        if payload.get("source_memories") is None:
            payload.pop("source_memories", None)
        if payload.get("query_hint") is None:
            payload.pop("query_hint", None)
        return payload

    async def recall_history(
        self,
        query: str,
        *,
        namespace: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        from dataclasses import asdict

        result = await self.built.recall_service.recall_history(
            query, namespace=namespace, limit=limit
        )
        payload = _to_jsonable(asdict(result))
        if payload.get("note") is None:
            payload.pop("note", None)
        return payload

    async def get_scalar_view_items(
        self,
        *,
        view_uuid: str,
        namespace: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        import asyncio

        from menhir.services.scalar_view_items import fetch_scalar_view_items

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("scalar view items unavailable: no graph adapter")
        return await asyncio.to_thread(
            fetch_scalar_view_items, adapter,
            view_uuid=view_uuid, namespace=namespace, offset=offset, limit=limit,
        )

    async def recall_timeline(
        self,
        *,
        namespace: str | None = None,
        query: str | None = None,
        subject: str | None = None,
        at: str | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        around: str | None = None,
        cursor: str | None = None,
        direction: str = "both",
        limit: int = 10,
        detail: str = "headline",
        facts: bool = False,
        history_view: str | None = None,
        history_offset: int | None = None,
        history_limit: int = 10,
    ) -> dict[str, Any]:
        from dataclasses import asdict

        result = await self.built.recall_service.recall_timeline(
            namespace=namespace,
            query=query,
            subject=subject,
            at=at,
            window_from=window_from,
            window_to=window_to,
            around=around,
            cursor=cursor,
            direction=direction,
            limit=limit,
            detail=detail,
            facts=facts,
            history_view=history_view,
            history_offset=history_offset,
            history_limit=history_limit,
        )
        payload = _to_jsonable(asdict(result))
        if payload.get("note") is None:
            payload.pop("note", None)
        return payload

    async def view_entropy(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        top_k: int = 20,
        max_views: int = 50,
    ) -> dict[str, Any]:
        from menhir.services.view_entropy import probe_view_reachability

        result = await probe_view_reachability(
            recall_service=self.built.recall_service,
            graph_adapter=self.built.graph_adapter,
            namespace=namespace,
            kind=kind,
            top_k=top_k,
            max_views=max_views,
        )
        return _to_jsonable(result)

    async def build_context(
        self,
        query: str,
        *,
        max_tokens: int = 4000,
        preset: str = "knowledge",
        session_id: str | None = None,
        include_scores: bool = False,
        namespace: str | None = None,
        include_warden_status: bool = False,
        exclude_todo_uuids: list[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        context_kwargs: dict[str, Any] = {}
        if include_warden_status:
            context_kwargs["include_warden_status"] = True
        if exclude_todo_uuids:
            context_kwargs["exclude_todo_uuids"] = {str(u) for u in exclude_todo_uuids}
        result = await self.built.context_builder.build_context(
            query,
            max_tokens=max_tokens,
            preset=parse_query_preset(preset),
            session_id=session_id or self._effective_session_id(),
            include_scores=include_scores,
            namespace=namespace,
            **context_kwargs,
        )
        return _to_jsonable(result)

    async def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        kwargs: dict[str, Any] = {}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memory_by_uuid, node_uuid, **kwargs
            )
        )

    async def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """One page of a silo's erasable records (#476). Ids are what delete_memories accepts.

        A pinned caller lists only its own silo, whatever it named.
        """
        requested = pinned_namespace() or (namespace or "").strip()
        if not requested:
            raise ValueError("namespace is required")
        safe_limit = max(1, min(int(limit), 100))
        rows = await self._off_loop(
            self.built.graph_adapter.list_namespace_records,
            requested,
            kind=kind,
            limit=safe_limit,
            after_id=after_id,
            source=source,
        )
        items = _to_jsonable(rows) or []
        return {
            "namespace": requested,
            "kind": kind,
            "items": items,
            "next_after_id": items[-1]["id"] if len(items) == safe_limit else None,
        }

    async def get_namespace_status(self, namespace: str) -> dict[str, Any]:
        """Whether *namespace* holds any record; unpinned callers also get similar spellings (#671).

        A pinned caller asks only about its own silo, and never learns other namespaces' names.
        """
        pin = pinned_namespace()
        return await self._off_loop(
            self.built.graph_adapter.namespace_status,
            pin or (namespace or ""),
            include_similar=not pin,
        )

    async def fetch_node_receipts(self, node_uuid: str) -> dict[str, Any] | None:
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_node_receipts, node_uuid
            )
        )

    async def fetch_recent_memories(
        self, limit: int = 20, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.fetch_recent_memories, **kwargs)
        )

    async def fetch_flagged_memories(
        self,
        limit: int = 50,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.fetch_flagged_memories, **kwargs)
        )

    async def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        return str(
            await self._off_loop(
                self.built.graph_adapter.fetch_flagged_memory_bootstrap_version, **kwargs
            )
        )

    async def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        kwargs: dict[str, Any] = {}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        counts = await self._off_loop(
            self.built.graph_adapter.fetch_flagged_pin_counts, **kwargs
        )
        return {str(scope): int(pins) for scope, pins in dict(counts).items()}

    async def fetch_memories_by_scope(
        self, scope: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memories_by_scope, scope, **kwargs
            )
        )

    async def fetch_memories_by_type(
        self, memory_type: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memories_by_type,
                memory_type,
                **kwargs,
            )
        )

    async def get_scan_fingerprint(self, project_name: str) -> str | None:
        return await self._off_loop(
            self.built.graph_adapter.get_scan_fingerprint, project_name
        )

    async def ingest_document(
        self,
        path: str,
        *,
        project: str | None,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
    ) -> dict[str, Any]:
        import asyncio

        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.domain.project_identity import OPERATOR_TIER, ProjectIdentityRefused
        from menhir.services.project_identity_service import settle_project_identity

        # SEC-02: confine non-operator callers to the allowed ingest roots before reading.
        tier = get_request_tier()
        p = ensure_ingest_path_allowed(path, tier=tier)
        # A FIFO or device file would block or never end the read below. A missing path keeps
        # its ordinary not-found error from the read.
        if p.exists() and not p.is_file():
            from menhir.core.ingest_guard import IngestPathNotAllowedError

            raise IngestPathNotAllowedError(f"ingest path {p} is not a regular file")
        structure_project = project or p.parent.name or p.stem
        structure_path = str(p.resolve())
        recorded_root_path = await self._off_loop(
            self.built.graph_adapter.get_project_root_path, structure_project
        )
        identity_root = recorded_root_path or str(p.parent.resolve())

        if identity_action and tier != OPERATOR_TIER:
            raise ProjectIdentityRefused(
                f"identity_action={identity_action!r} transfers a project identity and requires "
                f"{OPERATOR_TIER} tier; this request is {tier!r}. Document ingest does not "
                "require it."
            )

        # A document is a structural writer just as a project scan is. Settle before reading the
        # content or constructing narrative eligibility, so a decision response cannot drift into
        # either the structural graph or the semantic queue through a later branch.
        claim, resolution = await asyncio.to_thread(
            settle_project_identity,
            self.built.graph_adapter,
            root_path=identity_root,
            display_name=structure_project,
            identity_action=identity_action,
            adopt_project_id=adopt_project_id,
        )
        if claim is None:
            return resolution.as_dict()

        content_raw = await asyncio.to_thread(read_text_utf8, p)
        content_excerpt = content_raw[:2000]
        narrative = content_raw[:4000]

        await asyncio.to_thread(
            self.built.graph_adapter.write_document,
            str(p),
            content_excerpt,
            project=structure_project,
            structure_path=structure_path,
            project_id=claim.project_id,
            identity_generation=claim.generation,
            identity_root=identity_root,
            session_id=session_id,
            user_id=user_id,
            document_type=document_type,
        )
        return {
            "entity_written": True,
            "structure_project": structure_project,
            "structure_path": structure_path,
            "content_length": len(content_raw),
            "document_type": document_type,
            "narrative": f'Document "{p.name}" ({structure_project}):\n\n{narrative}',
        }

    async def scan_and_write_project(
        self,
        path: str,
        *,
        name: str | None,
        force: bool,
        session_id: str,
        user_id: str,
        force_identity: bool = False,
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
    ) -> dict[str, Any]:
        import asyncio
        import logging as _logging
        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.infrastructure.project_scanner import ProjectScanner
        _log = _logging.getLogger(__name__)
        from menhir.domain.project_identity import ensure_scan_root_owns_identity
        from menhir.infrastructure.repo_topology import classify_root
        # SEC-02: confine non-operator callers to the allowed ingest roots before scanning.
        tier = get_request_tier()
        path = str(ensure_ingest_path_allowed(path, tier=tier))
        project_name = name or path.rstrip("/\\").split("/")[-1].split("\\")[-1]

        # CF-257 phase 0. Project identity is a directory basename, so a worktree, a submodule or
        # a fork sharing that basename writes into the canonical project's silo -- and because the
        # fingerprint is looked up by the same name it mismatches, so the scan runs in full and
        # the per-project stale prune deletes the rows that copy does not have.
        #
        # Ordered BEFORE the scan, not before the write: scanning a large tree we are going to
        # refuse costs minutes for nothing, and the refusal does not depend on anything the scan
        # produces.
        topology = await asyncio.to_thread(classify_root, path)
        recorded_root_path = await self._off_loop(
            self.built.graph_adapter.get_project_root_path, project_name
        )
        ensure_scan_root_owns_identity(
            topology=topology,
            project_name=project_name,
            recorded_root_path=recorded_root_path,
            tier=tier,
            force=force_identity,
        )

        # CF-257 phase 1. Settle WHICH identity this scan writes under, before scanning: an
        # undecidable identity is not worth a multi-minute walk, and the decision cannot depend on
        # anything the scan produces. `project_id` is stamped alongside the name -- the MERGE key
        # is still the name until phase 3, so this records the identity without yet relying on it.
        from menhir.domain.project_identity import OPERATOR_TIER, ProjectIdentityRefused
        from menhir.services.project_identity_service import settle_project_identity

        # `scan_and_write_project` is agent tier by design -- scanning is ordinary work. But
        # `adopt` and `new` TRANSFER an identity: adopt re-points an existing project's id at a
        # different directory, and new abandons the id a checkout currently holds. Left at agent
        # tier, any caller could submit an arbitrary adopt_project_id and rebind a project it has
        # no relationship to. Scanning stays agent; changing which project a directory IS does not.
        #
        # FAIL CLOSED. `tier and tier != OPERATOR_TIER` let an UNBOUND tier through, and
        # `get_request_tier()` returns "" whenever no auth is configured or the ContextVar was
        # never set for this call -- so the gate was open on exactly the deployments least able
        # to notice. Identity transfer and `force_identity` both cross an identity boundary, so
        # both require the tier to be present AND to be operator. Ordinary scans remain available
        # without either override.
        if identity_action and tier != OPERATOR_TIER:
            raise ProjectIdentityRefused(
                f"identity_action={identity_action!r} transfers a project identity and requires "
                f"{OPERATOR_TIER} tier; this request is {tier!r}. Scanning does not require it."
            )

        claim, resolution = await asyncio.to_thread(
            settle_project_identity,
            self.built.graph_adapter,
            root_path=path,
            display_name=project_name,
            identity_action=identity_action,
            adopt_project_id=adopt_project_id,
        )
        if claim is None:
            # A typed result, not an exception: the callers are one-shot MCP and HTTP requests
            # with no interactive channel, and the watcher is unattended. Returning the payload
            # lets each decide -- retry with an action, or skip and report.
            return resolution.as_dict()

        scan_generation = await self._off_loop(
            self.built.graph_adapter.begin_structure_scan, claim
        )
        scanner = ProjectScanner()
        try:
            scan = await asyncio.to_thread(scanner.scan, path, project_name)
        except OSError as exc:
            # A failed walk leaves the existing index untouched. Give stdio callers
            # the reason through the backend refusal path instead of an opaque 500.
            raise ValueError(f"Project scan refused: {exc}") from exc
        # Carried on the scan so every writer under `write_project` stamps it without a second
        # parameter threaded through four batch helpers.
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        scan.scan_generation = scan_generation

        if not force:
            stored_fp = await self._off_loop(
                self.built.graph_adapter.get_scan_fingerprint, project_name,
                project_id=claim.project_id,
            )
            if stored_fp and stored_fp == scan.scan_fingerprint:
                # Same files, possibly a new commit: keep the evidence binding current.
                await self._off_loop(
                    self.built.graph_adapter.refresh_indexed_binding,
                    project_name,
                    scan.scan_fingerprint,
                    scan.indexed_commit,
                    scan.indexed_repository,
                    scan.indexed_dirty,
                    claim=claim,
                    scan_generation=scan_generation,
                )
                return {
                    "counts": {},
                    "narrative": "",
                    "skipped": True,
                    "project_id": claim.project_id,
                }
            _log.debug(
                "Fingerprint mismatch: project=%s stored=%s computed=%s",
                project_name,
                stored_fp,
                scan.scan_fingerprint,
            )

        narrative = build_project_narrative(scan)
        meta = {
            "dirs": len(scan.directories),
            "files": len(scan.files),
            "deps": len(scan.dependencies),
            "endpoints": len(scan.endpoints),
            "imports": len(scan.imports),
            "test_edges": len(scan.test_edges),
            "cross_refs": len(scan.cross_project_refs),
            "symbols": len(scan.symbols),
            "call_edges": len(scan.call_edges),
        }

        # Write in background — Neo4j MERGE for thousands of symbols/edges can exceed
        # the HTTP client timeout.  Scan meta is available immediately; write completes
        # asynchronously and is logged on completion.
        async def _do_write() -> None:
            try:
                # CF-257 phase 0. The ownership decision above was made BEFORE the scan, and
                # scanning a large tree takes minutes; this task then runs later still. In that
                # window another root can claim the name, or this directory can become a
                # worktree -- after which the write below would land under an identity that is no
                # longer this root's, and the per-project stale prune would delete the other
                # copy's files. Re-checked here for the same reason `_background_symbol_rescan`
                # re-checks: a detached task cannot inherit a decision's freshness, only its
                # value. The root was scannable moments ago, so shape is observable and the full
                # refusal applies.
                from menhir.domain.project_identity import (
                    ProjectIdentityRefused, ensure_scan_root_owns_identity,
                )
                from menhir.infrastructure.repo_topology import classify_root
                try:
                    ensure_scan_root_owns_identity(
                        topology=await asyncio.to_thread(classify_root, path),
                        project_name=project_name,
                        recorded_root_path=await self._off_loop(
                            self.built.graph_adapter.get_project_root_path, project_name
                        ),
                        tier=tier,
                        force=force_identity,
                    )
                except ProjectIdentityRefused as exc:
                    _log.warning(
                        "scan_and_write_project write refused: project=%s error=%s",
                        project_name, exc,
                    )
                    _push_background_error(
                        session_id, f"ingest {project_name} refused: {exc}"
                    )
                    return
                counts = await asyncio.to_thread(
                    self.built.graph_adapter.write_project_structure,
                    scan,
                    session_id,
                    user_id,
                )
                _log.info(
                    "scan_and_write_project complete: project=%s entities=%s edges=%s symbols=%d call_edges=%d",
                    project_name,
                    counts.get("entities"),
                    counts.get("edges"),
                    len(scan.symbols),
                    len(scan.call_edges),
                )
            except Exception as exc:
                _log.warning(
                    "scan_and_write_project write failed: project=%s error=%s",
                    project_name,
                    exc,
                )
                _push_background_error(
                    session_id, f"ingest {project_name} failed: {exc}"
                )

        asyncio.create_task(_do_write(), name=f"menhir-ingest-{project_name}")
        return {
            "counts": {},
            "narrative": narrative,
            "skipped": False,
            "meta": meta,
            "background": True,
            "project_id": claim.project_id,
        }

    async def write_project_structure(
        self, scan: dict[str, Any], *, session_id: str, user_id: str
    ) -> dict[str, int]:
        """DEPRECATED (CF-257) -- removed after phase 3. Use `scan_and_write_project`.

        This writes a structure payload the CALLER produced and judges it with a `root_path` the
        same caller supplied, so the server classifies a path string rather than the directory
        that produced the payload. A stale or secondary checkout reporting the canonical path is
        accepted, and the write carries the per-project stale prune -- so it deletes rows. No
        metadata check closes that, because every input to the check is caller-controlled.

        Operator tier is a MIGRATION BRIDGE, not the design: it makes the failure loud for
        agent-tier callers while legitimate use is measured. Removal is gated on an observation
        window through phase 3 showing no admitted calls, plus a release note.
        """
        import asyncio as _asyncio

        from menhir.core.ingest_guard import ensure_ingest_path_allowed
        from menhir.domain.project_identity import (
            ProjectIdentityRefused,
            ensure_scan_root_owns_identity,
        )
        from menhir.infrastructure.repo_topology import classify_root

        scan_obj = _project_scan_from_dict(scan)

        # CF-257 phase 0, second entry point. `scan_and_write_project` scans and writes; THIS
        # writes a scan the caller already produced, at agent tier, so guarding only the former
        # left the refusals bypassable by choosing this endpoint instead -- an older or
        # client-side scanner can submit a worktree's or a fork's structure under a canonical
        # project's name and it lands unchallenged.
        #
        # This is the same miss SEC-02 records in the block below ("The guard was applied to that
        # sibling and skipped here"), in the same function, one guard later. A new refusal has to
        # be applied to every writer, not to the path where the refusal was conceived.
        #
        # `allow_unobservable_root`: the payload's root_path may legitimately name a directory
        # that exists only on the sender's machine, so shape cannot be observed here. That makes
        # the worktree/submodule refusal unavailable BY CONSTRUCTION on this path -- stated
        # rather than silently true -- while the recorded-root refusal, which is what catches a
        # fork, still applies with full force.
        identity_tier = get_request_tier()
        # CF-257. Identity here is VALIDATED against the graph, never SETTLED from the payload.
        #
        # Settling was the bypass. `settle_project_identity` mints and binds, so calling it with a
        # caller-supplied `root_path` let this endpoint CREATE an identity for any path string --
        # or, worse, resolve to an existing project's id and write a caller-authored payload into
        # its silo, complete with the per-project stale prune. A non-null `project_id` proved only
        # that the field was populated, which is not a fact about the sender.
        #
        # What can be established here is narrow but real: whether THIS host has an active binding
        # for the claimed directory. That is server-side state keyed on (host, normalized root),
        # not anything the caller sends. It holds only when the sender is on the same machine as
        # the server -- which is the in-process MCP case, the one legitimate remaining use -- and
        # refuses everything else, as the review requires. Refusals are still recorded, so the
        # observation window continues to measure the endpoint while it is closed to misuse.
        backend = self.built.graph_adapter.backend
        supplied_id = getattr(scan_obj, "project_id", None)
        bound_id = None
        if scan_obj.root_path:
            bound_id = await _asyncio.to_thread(
                backend.active_project_id_for_root, scan_obj.root_path
            )
        if not bound_id:
            raise ProjectIdentityRefused(
                f"write_project_structure cannot establish an identity for "
                f"{scan_obj.root_path!r}: no active project binding exists for that directory on "
                f"this host. This endpoint judges a payload by a path the caller supplied, so an "
                f"identity it cannot verify server-side is refused rather than invented. Use "
                f"scan_and_write_project, which scans the directory it writes."
            )
        if supplied_id and supplied_id != bound_id:
            raise ProjectIdentityRefused(
                f"write_project_structure was given project_id={supplied_id!r} for "
                f"{scan_obj.root_path!r}, which is bound to {bound_id!r} on this host. A supplied "
                f"identity must match the authoritative binding for the directory it claims."
            )
        # Re-bind the id we just read. Idempotent for an already-correct binding (the MERGE sets
        # `claim_generation` only ON CREATE), and it stamps `root_key` on a binding written before
        # that property existed, which is what lets the write boundary match on it at all.
        #
        # #98. It must NOT supply the claim generation. This used to overwrite
        # `scan_obj.identity_generation` with the value read back here, microseconds before the
        # fence compared that field against the same row -- so the compare-and-set compared a
        # number with itself and could never fail. The race the generation exists to catch (the
        # caller settles, time passes, the identity transfers to another checkout, the caller
        # writes anyway) was wide open on this path, which is the one path where the caller is
        # furthest away in time from its own scan.
        #
        # The generation therefore comes from the CALLER and is passed through untouched. This
        # call may reject; it may not supply.
        if scan_obj.identity_generation is None:
            raise ProjectIdentityRefused(
                "write_project_structure requires the identity_generation the caller settled its "
                "scan under. Without it there is nothing to compare the current binding against, "
                "and a write admitted on a generation the server filled in for itself is not "
                "checked at all. Re-scan and resubmit, or use scan_and_write_project."
            )

        await _asyncio.to_thread(
            backend.project_identity_bindings().bind_project_identity,
            project_id=bound_id,
            root_path=scan_obj.root_path,
        )
        scan_obj.project_id = bound_id
        ensure_scan_root_owns_identity(
            topology=await _asyncio.to_thread(classify_root, scan_obj.root_path),
            project_name=scan_obj.name,
            recorded_root_path=await self._off_loop(
                self.built.graph_adapter.get_project_root_path, scan_obj.name
            ),
            tier=identity_tier,
            force=False,
            allow_unobservable_root=True,
        )

        # If 'symbols' key is absent, the sender is an older MCP process that
        # predates symbol extraction.  Write the structural data now (fast), then
        # fire off a background task to rescan and fill in symbol nodes.
        if "symbols" not in scan:
            # SEC-02: the rescan reads the caller-supplied root off disk, so it is subject to the
            # same containment policy as ingest_document. The guard was applied to that sibling
            # and skipped here, which let an agent-tier caller have ProjectScanner walk any
            # directory on the host and persist its structure (signatures include default
            # argument values). The tier is captured HERE, on the request, because it lives in a
            # ContextVar that a detached task is not guaranteed to inherit.
            tier = get_request_tier()
            root = str(ensure_ingest_path_allowed(scan_obj.root_path, tier=tier))
            name = scan_obj.name
            _asyncio.create_task(
                self._background_symbol_rescan(root, name, session_id, user_id, tier=tier),
                name=f"menhir-symbol-rescan-{name}",
            )
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.write_project_structure,
                scan_obj,
                session_id,
                user_id,
            )
        )

    async def _background_symbol_rescan(
        self, root: str, name: str, session_id: str, user_id: str, *, tier: str | None
    ) -> None:
        import asyncio as _asyncio
        import logging as _logging
        import os as _os
        from menhir.core.ingest_guard import IngestPathNotAllowedError, ensure_ingest_path_allowed
        from menhir.infrastructure.project_scanner import ProjectScanner as _PS

        _log = _logging.getLogger(__name__)
        if not root or not await _asyncio.to_thread(_os.path.isdir, root):
            return
        # Re-checked here rather than trusted from the scheduling site: this coroutine is a
        # detached task and the tier it must be judged against is the one passed in, never a
        # ContextVar read from whatever context happens to be current when it runs.
        try:
            root = str(ensure_ingest_path_allowed(root, tier=tier))
        except IngestPathNotAllowedError as exc:
            _log.warning("Background symbol rescan refused: project=%s error=%s", name, exc)
            return
        # Re-checked here for the reason stated directly above about the ingest path: this is a
        # detached task, so the decision made at the scheduling site is stale by the time it runs.
        # The directory can be replaced by a worktree, or the project can be claimed by another
        # root, in that window -- and unlike the caller-supplied write, this one reads the tree
        # off disk, so the shape IS observable and the full refusal applies.
        from menhir.domain.project_identity import (
            ProjectIdentityRefused, ensure_scan_root_owns_identity,
        )
        from menhir.infrastructure.repo_topology import classify_root
        try:
            ensure_scan_root_owns_identity(
                topology=await _asyncio.to_thread(classify_root, root),
                project_name=name,
                recorded_root_path=await _asyncio.to_thread(
                    self.built.graph_adapter.get_project_root_path, name
                ),
                tier=tier,
                force=False,
            )
        except ProjectIdentityRefused as exc:
            _log.warning("Background symbol rescan refused: project=%s error=%s", name, exc)
            return
        # CF-257. This writer produces its OWN scan, so it carries no identity from the request
        # that scheduled it -- and the choke point refuses an id-less scan, which would have made
        # every symbol rescan a silent failure. It settles with no action: this path may resolve
        # an identity that already exists, never transfer one, because it runs detached from any
        # caller that could hold operator authority.
        from menhir.services.project_identity_service import settle_project_identity
        try:
            rescan_claim, resolution = await _asyncio.to_thread(
                settle_project_identity,
                self.built.graph_adapter,
                root_path=root,
                display_name=name,
            )
        except Exception as exc:
            _log.warning("Background symbol rescan identity failed: project=%s error=%s", name, exc)
            return
        if rescan_claim is None:
            _log.warning(
                "Background symbol rescan skipped: project=%s needs an identity decision (%s)",
                name, resolution.reason,
            )
            return
        try:
            scan_generation = await _asyncio.to_thread(
                self.built.graph_adapter.begin_structure_scan, rescan_claim
            )
            fresh_scan = await _asyncio.to_thread(_PS().scan, root, name)
            fresh_scan.project_id = rescan_claim.project_id
            fresh_scan.identity_generation = rescan_claim.generation
            fresh_scan.scan_generation = scan_generation
            await _asyncio.to_thread(
                self.built.graph_adapter.write_project_structure,
                fresh_scan,
                session_id,
                user_id,
            )
            _log.info(
                "Background symbol rescan complete: project=%s symbols=%d",
                name,
                len(fresh_scan.symbols),
            )
        except Exception as exc:
            _log.warning(
                "Background symbol rescan failed: project=%s error=%s", name, exc
            )
            _push_background_error(session_id, f"symbol-rescan {name} failed: {exc}")

    async def query_structure(
        self, project: str, query_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        if query_type == "projects":
            return _to_jsonable(
                await self._off_loop(self.built.graph_adapter.list_structure_projects)
            )
        if query_type == "orphan_structure_projects":
            return _to_jsonable(
                await self._off_loop(self.built.graph_adapter.list_orphan_structure_projects)
            )
        if query_type == "beacon_evidence":
            # `project` is the stable project id. Refusals come back as {"error": ...} so the
            # MCP tool can report them without an exception crossing the transport.
            from menhir.services.beacon_evidence import (
                BeaconEvidenceError,
                build_provider_evidence,
            )

            try:
                return await self._off_loop(
                    build_provider_evidence, self.built.graph_adapter, project
                )
            except BeaconEvidenceError as exc:
                return {"error": str(exc)}
        if query_type == "beacon_projects_for_repository":
            # `project` is a repository origin: which indexed projects Beacon may ask for.
            from menhir.services.beacon_evidence import (
                BeaconEvidenceError,
                find_projects_by_repository,
            )

            try:
                return {
                    "projects": await self._off_loop(
                        find_projects_by_repository, self.built.graph_adapter, project
                    )
                }
            except BeaconEvidenceError as exc:
                return {"error": str(exc)}
        if query_type == "documents":
            # params: optional path_filter (via "path"), document_type (via "doc_type")
            path_filter = params.get("path", "") if params else ""
            doc_type = params.get("doc_type") if params else None
            return _to_jsonable(
                await self._off_loop(
                    self.built.graph_adapter.query_documents,
                    project,
                    path_filter=path_filter,
                    document_type=doc_type,
                )
            )
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.query_structure,
                project,
                query_type,
                **(params or {}),
            )
        )
