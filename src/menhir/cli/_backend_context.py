"""Thin HTTP client for hook fast-path reads and context recall via the menhir backend."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx


@dataclass
class BackendContextBuilder:
    """Proxies hook fast-path reads and build_context() calls to /api/internal/backend/{op}."""

    backend_url: str
    api_key: str = ""
    client_name: str = ""

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        # A server with client restrictions refuses a caller that sends no declared name.
        client_name = (self.client_name or "").strip()
        # HTTP headers cannot carry other names; sending one would fail every request.
        if client_name and client_name.isascii() and client_name.isprintable():
            headers["x-menhir-client-name"] = client_name
        return headers

    def _post_sync(self, operation: str, payload: dict[str, Any]) -> object:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{self.backend_url}/api/internal/backend/{operation}",
                json=payload,
                headers=self._headers(),
            )
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                # Imported on failure only: the hooks' fast path must not load the client.
                from menhir.core.backend_client import _raise_erased_write_refusal

                _raise_erased_write_refusal(exc.response)
                raise
            return resp.json()

    def fetch_flagged_memories(
        self,
        *,
        limit: int = 10,
        workspace: str | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"limit": limit, "workspace": workspace}
        if namespace is not None:
            payload["namespace"] = namespace
        data = self._post_sync("fetch_flagged_memories", payload)
        return list(data) if isinstance(data, list) else list(data.get("memories", []))

    def list_todos(
        self,
        *,
        status: str = "open",
        limit: int = 5,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"status": status, "limit": limit, "namespace": namespace}
        data = self._post_sync("list_todos", payload)
        return list(data) if isinstance(data, list) else list(data.get("todos", []))

    def list_temporal_in_window(
        self,
        *,
        window_days: int = 30,
        namespace: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "window_days": window_days,
            "namespace": namespace,
            "limit": limit,
        }
        data = self._post_sync("list_temporal_in_window", payload)
        return list(data) if isinstance(data, list) else list(data.get("memories", []))

    def record_turn_evidence(self, **kwargs: object) -> dict[str, Any]:
        data = self._post_sync("record_turn_evidence", dict(kwargs))
        return dict(data) if isinstance(data, dict) else {}

    async def build_context(
        self,
        query: str,
        *,
        max_tokens: int = 1500,
        preset: object | None = None,
        namespace: str | None = None,
        exclude_todo_uuids: Collection[str] | None = None,
    ) -> SimpleNamespace:
        payload: dict[str, Any] = {
            "query": query,
            "max_tokens": max_tokens,
            "namespace": namespace,
            "update_access": False,
        }
        if preset is not None:
            payload["preset"] = preset.value if hasattr(preset, "value") else str(preset)
        if exclude_todo_uuids:
            payload["exclude_todo_uuids"] = sorted(str(u) for u in exclude_todo_uuids)

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.backend_url}/api/internal/backend/build_context",
                json=payload,
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()

        from menhir.domain.payload_scrub import scrub_payload

        # Fail closed: PayloadScrubFailed propagates and the hook drops the context.
        return SimpleNamespace(context=scrub_payload(data.get("context", "")))
