"""HTTP client for the operations behind Menhir's ``core`` tool profile."""

from __future__ import annotations

import uuid
from types import TracebackType
from typing import Any, Self

import httpx

#: Server operations this client calls, by method. The Menhir repository tests that each one
#: exists on the server's backend and accepts the arguments this client sends.
CLIENT_OPERATIONS: dict[str, str] = {
    "recall": "recall",
    "recall_history": "recall_history",
    "recall_timeline": "recall_timeline",
    "build_context": "build_context",
    "get_scalar_view_items": "get_scalar_view_items",
    "query_structure": "query_structure",
    "add_memory": "queue_episode",
    "read_flagged_memories": "fetch_flagged_memories",
    "get_memory": "fetch_memory_by_uuid",
    "get_receipts": "fetch_node_receipts",
    "add_todo": "create_todo",
    "list_todos": "list_todos",
    "get_todo": "get_todo",
    "close_todo": "close_todo",
    "close_stale_todos": "close_stale_todos",
}

_DISPATCH = "/api/internal/backend/{operation}"


class MenhirError(Exception):
    """The server refused or failed a request. ``status_code`` and ``detail`` say why."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"{status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class MenhirClient:
    """Async client for a running Menhir server.

    ``api_key`` is a client token for the server (sent as a bearer token). ``client_name``,
    ``client_id`` and ``user_id`` are sent as Menhir's identity headers only when given; the
    server may bind a namespace pin and a tool allowlist to the client name. ``add_memory``
    records ``user_id`` (default ``menhir-client``) and one session id per client instance.
    Use as an async context manager, or call ``aclose()``.
    """

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        client_name: str | None = None,
        client_id: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        timeout_s: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        from menhir_client import __version__

        self._base_url = base_url.rstrip("/")
        self._user_id = (user_id or "").strip() or "menhir-client"
        self._session_id = session_id or f"menhir-client-{uuid.uuid4().hex[:12]}"
        headers = {"User-Agent": f"archolith-menhir-client/{__version__}"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        for name, value in (
            ("x-menhir-client-name", client_name),
            ("x-menhir-client-id", client_id),
            ("x-menhir-user-id", user_id),
            ("x-menhir-session-id", self._session_id),
        ):
            if value and value.strip():
                headers[name] = value.strip()
        self._headers = headers
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(base_url=self._base_url, timeout=timeout_s)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        operation = CLIENT_OPERATIONS[method]
        body = {key: value for key, value in payload.items() if value is not None}
        response = await self._http.post(
            _DISPATCH.format(operation=operation), json=body, headers=self._headers,
        )
        if response.is_error:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = None
            raise MenhirError(response.status_code, str(detail or response.reason_phrase))
        return response.json() if response.content else None

    # Recall and context

    async def recall(
        self,
        query: str,
        *,
        namespace: str | None = None,
        preset: str = "knowledge",
        limit: int | None = None,
        file_context: str | None = None,
        file_context_project: str | None = None,
        include_invalidated: bool = False,
        source_memory_limit: int | None = None,
    ) -> dict[str, Any]:
        """Ranked memories for ``query``, with temporal facts and source memories."""
        return await self._call("recall", {
            "query": query,
            "namespace": namespace,
            "preset": preset,
            "limit": limit,
            "limit_is_explicit": True if limit is not None else None,
            "file_context": file_context,
            "file_context_project": file_context_project,
            "include_invalidated": include_invalidated,
            "source_memory_limit": source_memory_limit,
        })

    async def recall_history(
        self, query: str, *, namespace: str | None = None, limit: int = 30,
    ) -> dict[str, Any]:
        """How a fact changed over time."""
        return await self._call("recall_history", {"query": query, "namespace": namespace, "limit": limit})

    async def recall_timeline(
        self,
        *,
        namespace: str | None = None,
        query: str | None = None,
        subject: str | None = None,
        at: str | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        cursor: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Events in time order, optionally around a moment or inside a window."""
        return await self._call("recall_timeline", {
            "namespace": namespace, "query": query, "subject": subject, "at": at,
            "window_from": window_from, "window_to": window_to, "cursor": cursor, "limit": limit,
        })

    async def build_context(
        self, query: str, *, namespace: str | None = None, max_tokens: int = 4000, preset: str = "knowledge",
    ) -> dict[str, Any]:
        """A token-bounded context block for ``query``."""
        return await self._call("build_context", {
            "query": query, "namespace": namespace, "max_tokens": max_tokens, "preset": preset,
            "session_id": self._session_id,
        })

    async def get_scalar_view_items(
        self, view_uuid: str, *, namespace: str | None = None, offset: int = 0, limit: int = 20,
    ) -> dict[str, Any]:
        """The items behind one current-value View."""
        return await self._call("get_scalar_view_items", {
            "view_uuid": view_uuid, "namespace": namespace, "offset": offset, "limit": limit,
        })

    async def query_structure(
        self, project: str, query_type: str, params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | list[Any]:
        """Code-graph queries: files, imports, endpoints, blast_radius, affected_tests and others."""
        return await self._call("query_structure", {"project": project, "query_type": query_type, "params": params or {}})

    async def read_flagged_memories(
        self, *, namespace: str | None = None, workspace: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Pinned memories, for session startup."""
        return await self._call("read_flagged_memories", {"namespace": namespace, "workspace": workspace, "limit": limit})

    async def get_memory(self, node_uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        """One memory by uuid, or None."""
        return await self._call("get_memory", {"node_uuid": node_uuid, "namespace": namespace})

    async def get_receipts(self, node_uuid: str) -> dict[str, Any] | None:
        """Provenance receipts for one node: which sources it came from."""
        return await self._call("get_receipts", {"node_uuid": node_uuid})

    # Writes

    async def add_memory(
        self,
        text: str,
        *,
        namespace: str | None = None,
        source: str = "menhir-client",
        occurred_at: str | None = None,
        role: str | None = None,
        user_statement: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Queue a memory for enrichment. Returns the episode id and queue state."""
        return await self._call("add_memory", {
            "text": text,
            "user_id": self._user_id,
            "session_id": self._session_id,
            "source": source,
            "namespace": namespace,
            "occurred_at": occurred_at,
            "role": role,
            "user_statement": user_statement,
            "idempotency_key": idempotency_key,
        })

    # Todos

    async def add_todo(
        self,
        content: str,
        *,
        namespace: str | None = None,
        priority: str = "normal",
        code_ref: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        source: str = "menhir-client",
    ) -> dict[str, Any]:
        return await self._call("add_todo", {
            "content": content, "namespace": namespace, "priority": priority, "code_ref": code_ref,
            "structure_project": structure_project, "due_date": due_date, "source": source,
        })

    async def list_todos(
        self, *, namespace: str | None = None, status: str = "open", limit: int = 50,
    ) -> list[dict[str, Any]]:
        return await self._call("list_todos", {"namespace": namespace, "status": status, "limit": limit})

    async def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return await self._call("get_todo", {"uuid": uuid, "namespace": namespace})

    async def close_todo(self, uuid: str) -> bool:
        return bool(await self._call("close_todo", {"uuid": uuid}))

    async def close_stale_todos(
        self, *, namespace: str | None = None, older_than_days: int = 60, dry_run: bool = True,
    ) -> dict[str, Any]:
        return await self._call("close_stale_todos", {
            "namespace": namespace, "older_than_days": older_than_days, "dry_run": dry_run,
        })
