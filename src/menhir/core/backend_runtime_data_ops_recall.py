"""Recall, timeline, scalar-view, and context reads.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from menhir.config import MemorySettings
from menhir.core.request_context import get_request_session
from menhir.core.tenancy import pinned_namespace_for
from menhir.domain.namespace import optional_recall_namespace
from menhir.domain.recall import normalize_source_memory_sources, parse_query_preset
from menhir.services.recall_support_pending import pending_memories_note
from .backend_shared import _to_jsonable

logger = logging.getLogger(__name__)

#: How long a finished recall waits for the still-processing count before answering without it.
_PENDING_NOTE_GRACE_S = 0.5


async def _note_within_grace(note_task: asyncio.Task[str | None]) -> str | None:
    """The count's note, or None (and the task cancelled) when it is not ready in time."""
    await asyncio.wait({note_task}, timeout=_PENDING_NOTE_GRACE_S)
    if note_task.done():
        return note_task.result()
    note_task.cancel()
    await asyncio.gather(note_task, return_exceptions=True)
    logger.warning("Pending-memory count was too slow; answering without the note")
    return None


def _without_empty_changes(payload: dict[str, Any], *sections: str) -> dict[str, Any]:
    """Drop ``changed_values`` where no stated value changed, so such a recall keeps its earlier shape."""
    for section in sections:
        for entry in payload.get(section) or ():
            if entry.get("preference_scope") is None:
                entry.pop("preference_scope", None)
            if not entry.get("changed_values"):
                entry.pop("changed_values", None)
            for fact in entry.get("temporal_facts") or ():
                for key in ("later_value", "unrequested"):
                    if not fact.get(key):
                        fact.pop(key, None)
    return payload


class RecallReadsMixin:
    """Recall, timeline, scalar-view, and context reads."""

    async def recall(
        self,
        query: str,
        *,
        preset: str = "knowledge",
        limit: int = 10,
        limit_is_explicit: bool = False,
        include_session: bool = False,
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
        recall_service = self.built.recall_service
        session_id = self._effective_session_id()
        # The count of memories still being processed runs beside the recall; a slow count is
        # dropped, never waited out. A failed or cancelled recall must not leave it running.
        note_task = asyncio.create_task(pending_memories_note(
            recall_service.graph_adapter,
            namespace=namespace, include_session=include_session, session_id=session_id,
        ))
        try:
            result = await recall_service.recall(
                query,
                preset=parse_query_preset(preset),
                limit=limit,
                include_session=include_session,
                session_id=session_id,
                file_context=file_context,
                file_context_project=file_context_project,
                namespace=namespace,
                include_invalidated=include_invalidated,
                **frontier_kwargs,
            )
            pending_note = await _note_within_grace(note_task)
        except BaseException:
            note_task.cancel()
            await asyncio.gather(note_task, return_exceptions=True)
            raise
        payload = _to_jsonable(result)
        if pending_note:
            existing = payload.get("note")
            payload["note"] = f"{existing} | {pending_note}" if existing else pending_note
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
        if payload.get("entity_profiles") is None:
            # Additive entity-profile section: absent unless the flag is on and profiles were built.
            payload.pop("entity_profiles", None)
        return _without_empty_changes(payload, "results", "source_memories")

    async def recall_history(
        self,
        query: str,
        *,
        namespace: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        from dataclasses import asdict

        # A verified in-process caller has the same read filter as REST/MCP.
        # Only the pin overrides input; an unpinned None and explicit '' remain distinct.
        session = get_request_session() or getattr(self, "caller_session", None)
        client_name = getattr(session, "client_name", None)
        if client_name:
            settings = getattr(self.built, "settings", None) or MemorySettings.from_env()
            namespace = pinned_namespace_for(client_name, settings) or namespace
        result = await self.built.recall_service.recall_history(query, namespace=namespace, limit=limit)
        payload = _to_jsonable(asdict(result))
        if payload.get("note") is None:
            payload.pop("note", None)
        return _without_empty_changes(payload, "memories")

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

    async def get_entity_profile(
        self,
        *,
        subject: str,
        namespace: str | None = None,
        changes: str = "latest",
    ) -> dict[str, Any]:
        from menhir.services.entity_profile_service import profile_payload, run_entity_profile

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("entity profile unavailable: no graph adapter")
        # Resolve the namespace exactly as recall_timeline does (timeline_service.py:350):
        # decode the explicit-default aliases without changing omission policy, so None stays
        # global and a named input is matched exactly. The client pin is forced upstream
        # (_apply_pinned_namespace over MCP, _resolve_namespace over REST), as for the timeline.
        namespace = optional_recall_namespace(namespace)
        result = await run_entity_profile(
            adapter, subject=subject, namespace=namespace, changes=changes,
        )
        # Drop the additive identity keys when they hold nothing, so an unscored profile
        # serializes byte-for-byte as it did before identity match.
        return _to_jsonable(profile_payload(result))

    async def list_entities(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        from menhir.services.entity_profile_service import run_list_entities

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("entity list unavailable: no graph adapter")
        # Resolve the namespace exactly as get_entity_profile does, so an omitted or alias
        # namespace means the same silo on both list and profile reads.
        namespace = optional_recall_namespace(namespace)
        result = await run_list_entities(
            adapter, namespace=namespace, kind=kind, limit=limit, cursor=cursor,
        )
        return _to_jsonable(result)

    async def list_merge_proposals(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        from menhir.services.merge_proposal_service import list_merge_proposals

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("merge proposal list unavailable: no graph adapter")
        # Resolve the namespace exactly as list_entities does, so an omitted or alias namespace
        # means the same silo on both reads. The client pin is forced upstream
        # (_apply_pinned_namespace over MCP, _pin_backend_invoke_namespace over REST).
        namespace = optional_recall_namespace(namespace)
        # The pending_actions scan, journal and per-side profile reads are blocking; run them off
        # the event loop as the neighbours do (I7: read-only and bounded).
        result = await self._off_loop(
            list_merge_proposals, adapter, namespace=namespace, limit=limit,
        )
        return _to_jsonable(result)

    async def list_split_suggestions(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        from menhir.services.split_suggestion_service import list_split_suggestions

        adapter = getattr(self.built, "graph_adapter", None)
        if adapter is None:
            raise RuntimeError("split suggestion list unavailable: no graph adapter")
        # Resolve the namespace exactly as list_entities does, so an omitted or alias namespace
        # means the same silo on both reads. The client pin is forced upstream
        # (_apply_pinned_namespace over MCP, _pin_backend_invoke_namespace over REST).
        namespace = optional_recall_namespace(namespace)
        # The evidence read, decision store and per-person profile reads are blocking; run them
        # off the event loop as the neighbours do (I7: read-only and bounded).
        result = await self._off_loop(
            list_split_suggestions, adapter, namespace=namespace, limit=limit,
        )
        return _to_jsonable(result)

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
        update_access: bool = True,
        limit: int | None = None,
        counted_verdict_limit: int | None = None,
    ) -> dict[str, Any]:
        context_kwargs: dict[str, Any] = {}
        if update_access is False:
            context_kwargs["update_access"] = False
        if limit is not None:
            context_kwargs["limit"] = limit
        if counted_verdict_limit is not None:
            context_kwargs["counted_verdict_limit"] = counted_verdict_limit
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
        payload = _to_jsonable(result)
        for key in ("warden_status", "warden_notice"):
            if payload.get(key) is None:
                payload.pop(key, None)
        return payload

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
