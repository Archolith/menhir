"""Recall, timeline, and context delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

import httpx
from typing import Any
from menhir.domain.recall import normalize_source_memory_sources

class BackendRecallMixin:
    """Recall, timeline, and context delegates."""

    async def recall(
        self,
        query: str,
        *,
        preset: str = "knowledge",
        limit: int = 10,
        limit_is_explicit: bool = False,
        include_session: bool = False,
        include_invalidated: bool = False,
        trace: bool = False,
        file_context: str | None = None,
        file_context_project: str | None = None,
        namespace: str | None = None,
        source_memory_limit: int | None = None,
        counted_verdict_limit: int | None = None,
        include_warden_status: bool = False,
        source_memory_sources: list[str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "query": query,
            "preset": preset,
            "limit": limit,
            "include_session": include_session,
            "include_invalidated": include_invalidated,
            "file_context": file_context,
            "file_context_project": file_context_project,
            "namespace": namespace,
            "trace": trace,
        }
        if limit_is_explicit:
            params["limit_is_explicit"] = True
        if include_warden_status:
            params["include_warden_status"] = True
        if source_memory_limit is not None:
            params["source_memory_limit"] = int(source_memory_limit)
        if counted_verdict_limit is not None:
            params["counted_verdict_limit"] = int(counted_verdict_limit)
        if source_memory_sources is not None:
            params["source_memory_sources"] = list(normalize_source_memory_sources(source_memory_sources))
        if not limit_is_explicit:
            return await self._request("recall", params)
        try:
            return await self._request("recall", params)
        except httpx.HTTPStatusError as exc:
            # A server older than #661 rejects the unknown kwarg with a bare 500. Recall is a
            # read, so retry once without the flag; a real 500 fails the retry too and raises.
            if exc.response.status_code != 500:
                raise
            params.pop("limit_is_explicit")
            result = await self._request("recall", params)
        skew_note = (
            "The server did not accept an explicit limit and may have capped results; "
            "it may be older than this client."
        )
        if isinstance(result, dict):
            note = result.get("note")
            result["note"] = f"{note} | {skew_note}" if note else skew_note
        return result

    async def recall_history(
        self,
        query: str,
        *,
        namespace: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        return await self._request(
            "recall_history",
            {
                "query": query,
                "namespace": namespace,
                "limit": int(limit),
            },
        )

    async def get_scalar_view_items(
        self,
        *,
        view_uuid: str,
        namespace: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await self._request(
            "get_scalar_view_items",
            {
                "view_uuid": view_uuid,
                "namespace": namespace,
                "offset": int(offset),
                "limit": int(limit),
            },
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
        params: dict[str, Any] = {
            "namespace": namespace,
            "query": query,
            "subject": subject,
            "at": at,
            "window_from": window_from,
            "window_to": window_to,
            "around": around,
            "cursor": cursor,
            "direction": direction,
            "limit": int(limit),
            "detail": detail,
            "facts": bool(facts),
            "history_view": history_view,
            "history_offset": history_offset,
            "history_limit": int(history_limit),
        }
        return await self._request("recall_timeline", params)

    async def get_entity_profile(
        self,
        *,
        subject: str,
        namespace: str | None = None,
        changes: str = "latest",
    ) -> dict[str, Any]:
        return await self._request(
            "get_entity_profile",
            {"subject": subject, "namespace": namespace, "changes": changes},
        )

    async def list_entities(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "list_entities",
            {"namespace": namespace, "kind": kind, "limit": int(limit), "cursor": cursor},
        )

    async def list_merge_proposals(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"limit": int(limit)}
        if namespace:
            payload["namespace"] = namespace
        return await self._request("list_merge_proposals", payload)

    async def list_split_suggestions(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"limit": int(limit)}
        if namespace:
            payload["namespace"] = namespace
        return await self._request("list_split_suggestions", payload)

    async def view_entropy(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        top_k: int = 20,
        max_views: int = 50,
    ) -> dict[str, Any]:
        return await self._request(
            "view_entropy",
            {
                "namespace": namespace,
                "kind": kind,
                "top_k": top_k,
                "max_views": max_views,
            },
        )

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
        return await self._request(
            "build_context",
            {
                **({"update_access": False} if update_access is False else {}),
                **({"limit": limit} if limit is not None else {}),
                **(
                    {"counted_verdict_limit": counted_verdict_limit}
                    if counted_verdict_limit is not None
                    else {}
                ),
                "query": query,
                "max_tokens": max_tokens,
                "preset": preset,
                "session_id": session_id,
                "include_scores": include_scores,
                "namespace": namespace,
                **({"include_warden_status": True} if include_warden_status else {}),
                **(
                    {"exclude_todo_uuids": sorted(str(u) for u in exclude_todo_uuids)}
                    if exclude_todo_uuids
                    else {}
                ),
            },
        )

    async def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return await self._request(
            "fetch_memory_by_uuid", {"node_uuid": node_uuid, "namespace": namespace}
        )
