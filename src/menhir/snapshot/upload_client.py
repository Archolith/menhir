"""MCP clients for two separate protocols: source archives and structural observations.

Plan: ``.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`` (P2B).

Speaks MCP over HTTP directly to the remote server's snapshot tools. Deliberately NOT routed
through `BackendClient`: that talks the internal backend protocol at `/api/internal/backend/...`,
which does not forward MCP tool calls, so a deployment fronted by a backend-first proxy cannot
carry an upload. The MVP requires a direct remote MCP endpoint and says so plainly when it does not
have one, rather than failing with a 404 the user has to interpret.

**The server's chunk plan wins.** `begin` returns the chunk size the server negotiated, and every
chunk is cut to THAT, never to the local `SnapshotLimits` default. The server seeks to
``index * chunk_bytes`` when placing bytes, so a client that used its own size would write every
chunk at the wrong offset -- and each chunk's digest would still verify, because a chunk is
individually intact wherever it lands. The result is a bundle that passes every per-chunk check
and is silently wrong.
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, Literal

from menhir.config.loopback import is_loopback_host
from menhir.snapshot.protocol import PROVISIONAL_LIMITS, chunk_count, sha256_hex

__all__ = [
    "ObservationUploader",
    "SnapshotUploadError",
    "SnapshotUploader",
    "UploadOutcome",
]

#: Sent so the request is not refused by an edge before it reaches the origin. A Cloudflare zone
#: with Browser Integrity Check on rejects urllib's default signature, and a request with no agent
#: at all, with a 403 the origin never sees.
_USER_AGENT = "menhir-sync"

#: The receiver's code for a rejected declared size OR chunk size. Named here rather than imported
#: from `menhir.snapshot.receive`: that module is the SERVER half, and a client that imports it
#: would stop being a client -- the point of speaking a wire protocol is that the two halves can
#: ship separately. The string is part of the frozen contract.
_ERR_SIZE_REJECTED = "snapshot.upload.declared_size_rejected"
_ALLOW_INSECURE_BACKEND_ENV = "MENHIR_ALLOW_INSECURE_BACKEND_URL"
logger = logging.getLogger(__name__)


class SnapshotUploadError(RuntimeError):
    """A refusal or transport failure, carrying the server's stable code where there is one."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class UploadOutcome:
    upload_id: str
    state: str
    chunk_bytes: int
    total_chunks: int
    sent_chunks: int
    bytes_sent: int
    applied: dict[str, Any] | None = None


def _validated_base_url(base_url: str) -> str:
    """Keep the operator bearer key off plaintext non-loopback transports."""
    if (
        not isinstance(base_url, str)
        or base_url != base_url.strip()
        or any(ord(char) < 32 for char in base_url)
        or "?" in base_url
        or "#" in base_url
    ):
        raise SnapshotUploadError(
            "sync.transport.invalid_url", "the remote Menhir URL is invalid"
        )
    try:
        parsed = urllib.parse.urlsplit(base_url)
        host = parsed.hostname
        # Accessing port also rejects malformed authorities such as :not-a-port.
        parsed.port
    except (TypeError, ValueError) as exc:
        raise SnapshotUploadError(
            "sync.transport.invalid_url", "the remote Menhir URL is invalid"
        ) from exc

    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise SnapshotUploadError(
            "sync.transport.invalid_url",
            "the remote Menhir URL must be an HTTP(S) base URL without credentials or a query",
        )
    if parsed.scheme == "http" and not is_loopback_host(host):
        if os.getenv(_ALLOW_INSECURE_BACKEND_ENV, "").strip().lower() not in {
            "1", "true", "yes"
        }:
            raise SnapshotUploadError(
                "sync.transport.insecure_url",
                "refusing plaintext HTTP for a non-loopback sync target carrying an operator key; "
                f"use HTTPS or explicitly set {_ALLOW_INSECURE_BACKEND_ENV}=1",
            )
        logger.warning(
            "%s is set: sending the sync operator key to %s over plaintext HTTP",
            _ALLOW_INSECURE_BACKEND_ENV,
            host,
        )
    return base_url.rstrip("/")


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward an authenticated upload to a server-selected destination."""

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _open_no_redirect(request: urllib.request.Request, *, timeout: float):
    return urllib.request.build_opener(_RejectRedirect()).open(request, timeout=timeout)


class _ChunkUploader:
    """Drives begin -> chunk* -> status against one remote Menhir."""

    def __init__(
        self,
        base_url: str,
        *,
        auth_key: str,
        timeout_s: float = 120.0,
        user_agent: str = _USER_AGENT,
    ) -> None:
        self.endpoint = f"{_validated_base_url(base_url)}/mcp-http"
        self.auth_key = auth_key
        self.timeout_s = timeout_s
        self.user_agent = user_agent

    # -- transport ------------------------------------------------------------------------------

    def _post(self, tool: str, arguments: dict[str, Any]) -> str:
        """POST one tool call and return the raw response body, mapping transport failures."""
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {self.auth_key}",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        try:
            with _open_no_redirect(request, timeout=self.timeout_s) as response:
                raw = response.read().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SnapshotUploadError(
                "sync.server.unreadable_reply", "the server sent invalid UTF-8"
            ) from exc
        except urllib.error.HTTPError as exc:
            exc.close()  # an HTTPError holds the response socket until closed
            if 300 <= exc.code < 400:
                raise SnapshotUploadError(
                    "sync.transport.redirect_refused",
                    "the remote Menhir redirected an authenticated upload; refusing to forward "
                    "the operator key",
                ) from exc
            raise SnapshotUploadError(
                "sync.transport.http_error",
                f"the server answered HTTP {exc.code} at {self.endpoint}",
            ) from exc
        except http.client.HTTPException as exc:
            # IncompleteRead, BadStatusLine, RemoteDisconnected: the connection broke mid-reply.
            raise SnapshotUploadError(
                "sync.transport.unreachable",
                f"the connection to {self.endpoint} broke mid-reply: {type(exc).__name__}",
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SnapshotUploadError(
                "sync.transport.unreachable", f"could not reach {self.endpoint}: {exc}"
            ) from exc
        return raw

    @staticmethod
    def _raise_tool_refusal(tool: str, result: object, payload: object) -> None:
        """Surface the server's own code and message from an isError result envelope.

        The envelope is {ok: false, error: {code, message}}, either as the JSON text content or
        as structuredContent. Anything else returns so the caller reports tool_unavailable.
        """
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        for candidate in (payload, structured):
            if (
                isinstance(candidate, dict)
                and candidate.get("ok") is False
                and isinstance(candidate.get("error"), dict)
            ):
                error = candidate["error"]
                raise SnapshotUploadError(
                    str(error.get("code") or "sync.server.refused"),
                    str(error.get("message") or f"the server refused `{tool}`"),
                )

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raw = self._post(tool, arguments)
        parsed = _parse_mcp_body(raw)
        payload = _tool_payload(parsed)

        # "No such tool" arrives two different ways and both mean the same thing to a user. A
        # JSON-RPC `error` is the obvious one; the MCP server also answers with a normal result
        # carrying `isError` and a plain-text body, which is NOT JSON.
        result = parsed.get("result")
        is_error_result = isinstance(result, dict) and bool(result.get("isError"))
        if is_error_result and "error" not in parsed:
            self._raise_tool_refusal(tool, result, payload)
        if "error" in parsed or is_error_result:
            rpc_error = parsed.get("error")
            detail = (
                str(rpc_error.get("message", "")).strip()
                if isinstance(rpc_error, dict)
                else (payload if isinstance(payload, str) else "")
            ).strip()
            raise SnapshotUploadError(
                "sync.server.tool_unavailable",
                f"{self.endpoint} did not accept the `{tool}` tool ({detail or 'no detail'}). "
                "That server may have snapshot receive disabled, may be older than the snapshot "
                "tools, or may be a backend-first proxy, which cannot carry an upload.",
            )

        if not isinstance(payload, dict):
            raise SnapshotUploadError(
                "sync.server.unreadable_reply", f"could not read the reply to `{tool}`"
            )
        if payload.get("ok") is False:
            error = payload.get("error")
            if not isinstance(error, dict):
                error = {}
            raise SnapshotUploadError(
                str(error.get("code") or "sync.server.refused"),
                str(error.get("message") or f"the server refused `{tool}`"),
            )
        return payload

    def _abort_best_effort(
        self, kind: Literal["snapshot", "observation"], identity: dict[str, str]
    ) -> None:
        """Free the receiver slot without masking the original failure."""
        try:
            self._call(f"abort_project_{kind}", identity)
        except SnapshotUploadError:
            pass

    def _send(
        self,
        handle: BinaryIO,
        *,
        kind: Literal["snapshot", "observation"],
        begun: dict[str, Any],
        size: int,
        max_chunks: int | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadOutcome:
        """Only the local caller selects the protocol. Server replies cannot switch it."""
        upload_id = begun.get("upload_id")
        if not isinstance(upload_id, str) or not upload_id:
            raise SnapshotUploadError("sync.server.unreadable_reply", "missing upload identifier")
        identity = {"upload_id": upload_id}
        try:
            negotiated = begun.get("chunk_bytes")
            total_chunks = begun.get("total_chunks")
            if (
                type(negotiated) is not int
                or not 0 < negotiated <= PROVISIONAL_LIMITS.max_chunk_bytes
                or type(total_chunks) is not int
                or total_chunks != chunk_count(size, negotiated)
                or (max_chunks is not None and total_chunks > max_chunks)
            ):
                raise SnapshotUploadError(
                    "sync.server.unreadable_reply", "the server did not return a usable chunk plan"
                )

            sent = 0
            for index in range(total_chunks):
                try:
                    data = handle.read(negotiated)
                except OSError as exc:
                    # Use the same abort path as a short read, before the upload seals.
                    raise SnapshotUploadError(
                        "sync.source.unreadable", "the bundle could not be read for upload"
                    ) from exc
                if len(data) != min(size - sent, negotiated):
                    raise SnapshotUploadError("sync.source.changed", "upload size changed during transfer")
                self._call(
                    f"put_project_{kind}_chunk",
                    {
                        **identity,
                        "index": index,
                        "data_b64": base64.b64encode(data).decode("ascii"),
                        "declared_len": len(data),
                        "digest": sha256_hex(data),
                    },
                )
                sent += len(data)
                if progress is not None:
                    progress(index + 1, total_chunks)
        except SnapshotUploadError:
            self._abort_best_effort(kind, identity)
            raise
        # Every chunk was accepted, so the upload is SEALED on the server. A failing final
        # status call must not abort it (the pre-PR archive behaviour): the error propagates
        # and the sealed upload stays staged for the inactivity TTL.
        final = self._call(f"get_project_{kind}_status", identity)
        state = str(final.get("state") or "UNKNOWN")
        if kind == "observation" and state != "VALIDATED":
            self._abort_best_effort(kind, identity)
            raise SnapshotUploadError(
                "sync.observation.unvalidated", "the server did not validate this observation"
            )
        return UploadOutcome(
            upload_id=upload_id,
            state=state,
            chunk_bytes=negotiated,
            total_chunks=total_chunks,
            sent_chunks=total_chunks,
            bytes_sent=sent,
        )


class SnapshotUploader(_ChunkUploader):
    """Legacy archive upload. No observation tool accepts this format."""

    def upload(
        self,
        archive: Path,
        *,
        project_key: str,
        chunk_bytes: int | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadOutcome:
        """Send `archive` and return where it ended up.

        `chunk_bytes` is a REQUEST. What the server returns from `begin` is what is used, because
        the server places bytes by `index * chunk_bytes` and only it knows its own ceiling.
        """
        try:
            size = archive.stat().st_size
        except OSError as exc:
            raise SnapshotUploadError(
                "sync.source.unreadable", "the bundle could not be read for upload"
            ) from exc
        try:
            begun = self._call(
                "begin_project_snapshot",
                {"project_key": project_key, "declared_bytes": size, "chunk_bytes": chunk_bytes},
            )
        except SnapshotUploadError as exc:
            # The server REFUSES a chunk size above its ceiling rather than clamping it, so a
            # client that guesses high is turned away for a preference it does not need to hold.
            # Retry once with no request at all and take the server's default. Only the size
            # refusal is retried: any other code is a real refusal and must stand.
            if chunk_bytes is None or exc.code != _ERR_SIZE_REJECTED:
                raise
            begun = self._call(
                "begin_project_snapshot",
                {"project_key": project_key, "declared_bytes": size, "chunk_bytes": None},
            )
        try:
            handle = archive.open("rb")
        except OSError as exc:
            # The server already reserved an upload; free the slot rather than leave it to the TTL.
            upload_id = begun.get("upload_id")
            if isinstance(upload_id, str) and upload_id:
                try:
                    self._call("abort_project_snapshot", {"upload_id": upload_id})
                except SnapshotUploadError:
                    pass
            raise SnapshotUploadError(
                "sync.source.unreadable", "the bundle could not be read for upload"
            ) from exc
        with handle:
            return self._send(handle, kind="snapshot", begun=begun, size=size, progress=progress)


class ObservationUploader(_ChunkUploader):
    """Send a canonical observation only to a peer explicitly accepting its schema."""

    def upload_bytes(
        self,
        payload: bytes,
        *,
        project_key: str,
        host_label: str,
        root_path: str,
        scan_started_at: int,
        name: str | None = None,
        apply: bool = False,
    ) -> UploadOutcome:
        """Send a canonical observation only to a peer explicitly accepting its schema.

        The envelope travels in ``begin``; ``name`` is omitted when it is None. When
        ``apply`` is true and the upload reaches VALIDATED, ``apply_project_observation``
        is called through the same _call path and its verdict is carried on the outcome.
        """
        from menhir.snapshot.observation import (
            MAX_OBSERVATION_CHUNKS,
            OBSERVATION_VERSION,
            ObservationError,
            decode_observation,
            observation_contract,
        )
        from menhir.snapshot.observation_envelope import validate_envelope

        if not isinstance(project_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", project_key):
            raise SnapshotUploadError("sync.observation.project_key", "expected an opaque project key")
        try:
            decode_observation(payload)
        except ObservationError as exc:
            raise SnapshotUploadError("sync.observation.invalid", "invalid observation payload") from exc
        try:
            envelope = validate_envelope(host_label, root_path, scan_started_at, name)
        except ValueError as exc:
            raise SnapshotUploadError(
                getattr(exc, "code", "sync.observation.invalid_envelope"),
                str(exc),
            ) from exc
        contract = observation_contract()
        begun = self._call(
            "begin_project_observation",
            {
                "project_key": project_key,
                "declared_bytes": len(payload),
                "schema": contract["schema"],
                "scanner": contract["scanner"],
                "policy": contract["policy"],
                "languages": contract["languages"],
                "host_label": envelope.host_label,
                "root_path": envelope.root_path,
                "scan_started_at": envelope.scan_started_at,
                **({"name": envelope.name} if name is not None else {}),
            },
        )
        schema = begun.get("observation_schema")
        if type(schema) is not int or schema != OBSERVATION_VERSION:
            raise SnapshotUploadError(
                "sync.observation.incompatible",
                "server did not confirm observation v1 support. No project records were sent.",
            )
        with io.BytesIO(payload) as handle:
            outcome = self._send(
                handle, kind="observation", begun=begun, size=len(payload), max_chunks=MAX_OBSERVATION_CHUNKS,
            )
        if not apply:
            return outcome
        applied = self._call("apply_project_observation", {"upload_id": outcome.upload_id})
        return replace(outcome, applied=applied)


def _parse_mcp_body(body: str) -> dict[str, Any]:
    """Accept a plain JSON body or an SSE frame; the transport may use either."""
    text = body.strip()
    if text.startswith(("event:", "data:")):
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[len("data:") :].strip()
                break
    if not text:
        raise SnapshotUploadError("sync.server.unreadable_reply", "the server sent an empty reply")
    try:
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("expected a JSON object")
        return parsed
    except (ValueError, RecursionError) as exc:
        raise SnapshotUploadError(
            "sync.server.unreadable_reply", "the server did not send a JSON object"
        ) from exc


def _tool_payload(parsed: dict[str, Any]) -> Any:
    """Unwrap the tool's JSON out of the MCP envelope, tolerating either shape."""
    result = parsed.get("result")
    if not isinstance(result, dict):
        return parsed
    content = result.get("content")
    if isinstance(content, list) and not content and not result.get("isError"):
        # An envelope with no content carries no verdict. Returning the envelope itself would let
        # `_call` read it as a successful tool reply.
        return None
    if isinstance(content, list) and content and isinstance(content[0], dict):
        inner = content[0].get("text")
        if isinstance(inner, str):
            try:
                return json.loads(inner)
            except ValueError:
                return inner
    return result
