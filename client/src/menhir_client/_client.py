"""HTTP client for the recall, write and todo operations of Menhir's ``core`` tool profile."""

from __future__ import annotations

import json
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
    """A request failed. ``status_code`` and ``detail`` say why.

    ``status_code`` is the HTTP status, or ``None`` when no usable response arrived (a network
    error, or a success response that is not JSON). ``code`` and ``request_id`` are the server's
    error code and request id when it sent them; quote ``request_id`` when reporting a problem.
    """

    def __init__(
        self,
        status_code: int | None,
        detail: str,
        *,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(f"{status_code if status_code is not None else 'error'}: {detail}")
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.request_id = request_id


def _error_from(response: httpx.Response) -> MenhirError:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}
    detail = body.get("detail")
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, default=str)  # FastAPI validation errors carry a list
    if not detail:
        detail = response.reason_phrase or "request failed"
        if response.is_redirect:
            location = response.headers.get("location", "?")
            detail += f" (redirected to {location}; use that address as base_url)"
    return MenhirError(
        response.status_code, str(detail), code=body.get("code"), request_id=body.get("request_id"),
    )


class MenhirClient:
    """Async client for a running Menhir server.

    ``api_key`` is sent as a bearer token. ``client_name``, ``client_id``, ``user_id`` and the
    session id are sent as Menhir's identity headers; the server honours them only for its
    static API keys (see README). ``add_memory`` records ``user_id`` (default ``menhir-client``)
    and one session id per client instance. Requests always go to ``base_url``, and
    ``timeout_s`` applies to each one, also through a supplied ``http_client``. Use as an async
    context manager, or call ``aclose()``.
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
        self._timeout_s = timeout_s
        self._user_id = (user_id or "").strip() or "menhir-client"
        self._session_id = (session_id or "").strip() or f"menhir-client-{uuid.uuid4().hex[:12]}"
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
        self._http = http_client or httpx.AsyncClient(timeout=timeout_s)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP connection pool, unless the caller supplied ``http_client``."""
        if self._owns_client:
            await self._http.aclose()

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        operation = CLIENT_OPERATIONS[method]
        body = {key: value for key, value in payload.items() if value is not None}
        url = self._base_url + _DISPATCH.format(operation=operation)
        try:
            response = await self._http.post(url, json=body, headers=self._headers, timeout=self._timeout_s)
        except httpx.HTTPError as exc:
            raise MenhirError(None, f"{type(exc).__name__}: {exc}") from exc
        # Anything but 2xx is a failure, a redirect included: following one would drop a POST's
        # body, and returning it as a success would lose a write.
        if not response.is_success:
            raise _error_from(response)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise MenhirError(
                None, f"the server answered {response.status_code} with a body that is not JSON",
            ) from exc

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
        include_session: bool = True,
        wait_for_pending: bool = True,
    ) -> dict[str, Any]:
        """Ranked memories for ``query``, with temporal facts and source memories.

        Like the ``recall_memories`` tool, it includes this session's own memories that are not
        yet promoted and waits briefly for ones still being enriched, so a memory written with
        ``add_memory`` is found by the next ``recall``. ``limit`` defaults to the server's.
        """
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
            "include_session": include_session,
            "wait_for_pending": wait_for_pending,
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
        self, query: str, *, namespace: str | None = None, max_tokens: int = 2000, preset: str = "knowledge",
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
        """Code-graph queries: files, imports, endpoints, blast_radius, affected_tests and others.

        ``params`` are the keyword arguments of that query, for example ``{"path_filter": "src/"}``
        for ``files``. A client pinned to a namespace is refused this call (403).
        """
        return await self._call("query_structure", {"project": project, "query_type": query_type, "params": params or {}})

    async def read_flagged_memories(
        self, *, namespace: str | None = None, workspace: str | None = None, limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Pinned memories, for session startup. Raw rows, without the MCP tool's formatting."""
        return await self._call("read_flagged_memories", {"namespace": namespace, "workspace": workspace, "limit": limit})

    async def get_memory(self, node_uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        """One memory by uuid, or None."""
        return await self._call("get_memory", {"node_uuid": node_uuid, "namespace": namespace})

    async def get_receipts(self, node_uuid: str) -> dict[str, Any] | None:
        """Provenance receipts for one node: which sources it came from.

        A client pinned to a namespace is refused this call (403).
        """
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
        """Queue a memory for enrichment. Returns the episode id and queue state.

        Raises ``MenhirError`` with code ``write_failed`` when the server reports that the write
        failed.
        """
        result = await self._call("add_memory", {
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
        if isinstance(result, dict) and str(result.get("status") or "").lower() == "failed":
            reason = str(result.get("error") or "").strip() or "reason unavailable (see the server log)"
            raise MenhirError(200, f"Failed to store memory: {reason}", code="write_failed")
        return result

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
        """Create a todo. Returns the stored todo."""
        return await self._call("add_todo", {
            "content": content, "namespace": namespace, "priority": priority, "code_ref": code_ref,
            "structure_project": structure_project, "due_date": due_date, "source": source,
        })

    async def list_todos(
        self, *, namespace: str | None = None, status: str = "open", limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Todos with ``status``: "open" or "closed"."""
        return await self._call("list_todos", {"namespace": namespace, "status": status, "limit": limit})

    async def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        """One todo by uuid, or None."""
        return await self._call("get_todo", {"uuid": uuid, "namespace": namespace})

    async def close_todo(self, uuid: str) -> bool:
        """Close a todo by uuid. A client pinned to a namespace is refused this call (403)."""
        return bool(await self._call("close_todo", {"uuid": uuid}))

    async def close_stale_todos(
        self, *, namespace: str | None = None, older_than_days: int = 60, dry_run: bool = True,
    ) -> dict[str, Any]:
        """Close open todos older than ``older_than_days``. ``dry_run`` only lists them."""
        return await self._call("close_stale_todos", {
            "namespace": namespace, "older_than_days": older_than_days, "dry_run": dry_run,
        })
