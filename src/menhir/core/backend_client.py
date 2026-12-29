"""HTTP-backed backend adapter."""

from __future__ import annotations

import asyncio
from functools import lru_cache
from typing import Any

import httpx

from menhir.config import MemorySettings
from menhir.core.backend_config import resolve_backend_auth_key
from menhir.core.backend_protocol import MemoryBackend
from menhir.core.request_context import get_call_time_limit
from menhir.domain.erased_write import (
    ERASE_IN_PROGRESS_CODE,
    ERASED_CODE,
    erased_write_refusal_from_code,
)
from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.session import MemorySession

from .backend_client_ops import BackendClientOpsMixin
from .backend_shared import _push_client_warning

#: How much longer than the tool the HTTP read waits, so the tool's own limit ends the call.
_READ_MARGIN_S = 5.0


@lru_cache(maxsize=1)
def client_user_agent() -> str:
    """The agent this client identifies itself as.

    Not cosmetic, and not for analytics. A Cloudflare zone with Browser Integrity Check enabled
    refuses some HTTP client signatures at the edge with a 403 (error 1010) -- the request never
    reaches the origin, so the failure is indistinguishable from the server being down. Measured
    against a BIC-enabled zone: `Python-urllib/3.12` is refused and **so is a request with no
    User-Agent header at all**; `python-httpx/...` (httpx's default, which this client sent
    before) currently passes.

    So this is insurance, not a bug fix. The default works today, but the blocked-signature list
    belongs to Cloudflare and can change without notice, and the empty case is already blocked --
    which is the one a future refactor could reintroduce for free. Naming ourselves costs nothing
    and removes the whole class of silent edge rejection.

    Imported inside the function, matching `api/mcp_remote.py`: `menhir/__init__` resolves the
    version through package metadata, and a module-level import here would pull that into every
    importer of the client.
    """
    from menhir import __version__

    return f"menhir/{__version__}"


def _raise_erased_write_refusal(response: httpx.Response) -> None:
    """Restore a write an erase forbids from a 410 or 503 carrying its code; else do nothing."""
    expected = {410: ERASED_CODE, 503: ERASE_IN_PROGRESS_CODE}.get(response.status_code)
    if expected is None:
        return
    try:
        body = response.json()
        code, reason = body.get("code"), body.get("reason")
    except Exception:
        return
    if code != expected:
        return
    refusal = erased_write_refusal_from_code(code, str(reason or ""))
    if refusal is not None:
        raise refusal


def _raise_backend_refusal(response: httpx.Response) -> None:
    """Re-raise a backend refusal as the exception type the in-process backend raised."""
    _raise_erased_write_refusal(response)
    if response.status_code not in (400, 403, 409, 422, 500):
        return
    try:
        body = response.json()
        detail, code = body.get("detail"), body.get("code")
    except Exception:
        detail = code = None
    if not isinstance(detail, str):
        return
    if response.status_code == 500:
        # A failed erase: only this code is a known refusal, every other 500 stays an HTTP error.
        if code == "erasure_unfinished":
            from menhir.services.erasure_ended_mark import ErasureUnfinishedError

            raise ErasureUnfinishedError(detail)
        return
    if response.status_code in (400, 403, 422) and detail.startswith("Invalid preset "):
        raise InvalidQueryPresetError(detail)
    # #132. backend_invoke maps a backend ValueError to 400 and PermissionError to 403 with the
    # message as `detail`, so a tool's `except ValueError` sees the refusal in HTTP mode too.
    if response.status_code == 400:
        raise ValueError(detail)
    if response.status_code == 403:
        raise PermissionError(detail)
    if response.status_code == 409:
        _raise_erase_refused(response.json(), detail)
        # A structure rename refusal: restore the type the in-process backend raises.
        from menhir.infrastructure.structure_write_fence import StructureNameConflict

        raise StructureNameConflict(detail)


def _raise_erase_refused(payload: object, detail: str) -> None:
    """Restore a refused erase, with its reason and op id, from a 409 body."""
    if not isinstance(payload, dict) or payload.get("code") != "erase_refused":
        return
    from menhir.services.erasure_ended_mark import EraseRefusedError

    op_id = payload.get("op_id")
    raise EraseRefusedError(
        detail, reason=str(payload.get("reason") or ""), op_id=str(op_id) if op_id else None
    )


class BackendClient(BackendClientOpsMixin, MemoryBackend):
    """HTTP-backed backend adapter."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
        settings: MemorySettings | None = None,
        caller_session: MemorySession | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._client = client
        self._owns_client = client is None
        self._client_lock = asyncio.Lock()
        self._settings = settings or MemorySettings.from_env()
        self._caller_session = caller_session

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is None:
                self._client = httpx.AsyncClient(
                    base_url=self.base_url, timeout=self.timeout_s
                )
        return self._client

    def _default_headers(self) -> dict[str, str]:
        # Unconditional: every other header here is conditional on configuration, and an agent
        # that appears only when some setting happens to be set is the case that gets refused.
        headers: dict[str, str] = {"User-Agent": client_user_agent()}
        if self._caller_session is not None and self._caller_session.session_id:
            headers["x-menhir-session-id"] = self._caller_session.session_id
        key = resolve_backend_auth_key(self._settings)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        user_id = (self._settings.mcp_client_user_id or "").strip()
        if user_id:
            headers["x-menhir-user-id"] = user_id
        client_id = (self._settings.mcp_client_id or "").strip()
        if client_id:
            headers["x-menhir-client-id"] = client_id
        client_name = (self._settings.mcp_client_name or "").strip()
        if client_name:
            headers["x-menhir-client-name"] = client_name
        return headers

    async def aclose(self) -> None:
        if not self._owns_client or self._client is None:
            return
        client = self._client
        self._client = None
        await client.aclose()

    def _call_timeout(self) -> dict[str, httpx.Timeout]:
        """Wait for an answer as long as the calling tool may run (#1810).

        A shorter wait gives up on a write the server then finishes. Connecting keeps the short
        limit, so a server that is down is still noticed quickly.
        """
        limit = get_call_time_limit()
        if limit is None:
            return {}
        read = max(self.timeout_s, limit + _READ_MARGIN_S)
        return {"timeout": httpx.Timeout(self.timeout_s, read=read)}

    async def _request(
        self, operation: str, payload: dict[str, Any] | None = None
    ) -> Any:
        import json as _json

        client = await self._get_client()
        response = await client.post(
            f"/api/internal/backend/{operation}",
            json=payload or {},
            headers=self._default_headers(),
            **self._call_timeout(),
        )
        _raise_backend_refusal(response)
        response.raise_for_status()
        # x-yawn-bg-warnings is the deprecated spelling, still read so a new client
        # keeps working against a server that has not been upgraded yet.
        warnings_header = response.headers.get("x-menhir-bg-warnings", "") or response.headers.get(
            "x-yawn-bg-warnings", ""
        )
        if warnings_header:
            try:
                for w in _json.loads(warnings_header):
                    _push_client_warning(str(w))
            except Exception:
                pass
        if response.content:
            return response.json()
        return None
