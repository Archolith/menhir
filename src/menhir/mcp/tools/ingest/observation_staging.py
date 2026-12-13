"""Operator-only observation staging. A validated upload cannot publish a graph.

The legacy archive protocol has no reliable way to negotiate a content type. Distinct
tool names and a separate receiver root prevent downgrades and cross-format resumes.
"""

from __future__ import annotations

import asyncio
import base64
import re
import threading
from typing import Any

from menhir.infrastructure.paths import state_dir
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.snapshot_staging import (
    _StagingTool,
    _principal,
    _record_json,
)
from menhir.snapshot.observation import (
    MAX_OBSERVATION_BYTES,
    MAX_OBSERVATION_CHUNKS,
    OBSERVATION_VERSION,
    ObservationError,
    decode_observation,
)
from menhir.snapshot.protocol import (
    PROVISIONAL_LIMITS,
    b64_encoded_len,
    chunk_count,
    sha256_hex,
)
from menhir.snapshot.receive import (
    ReceiveError,
    StagingReceiver,
    UploadRecord,
    UploadState,
)

# Serialize sidecar updates and bound concurrent JSON expansion on this operator instance.
_LOCK = threading.Lock()


def _validate(receiver: StagingReceiver, record: UploadRecord) -> None:
    """Recheck persisted bytes on every SEALED read, including after a restart."""
    try:
        with (receiver.root / record.upload_id / "blob").open("rb") as stream:
            payload = stream.read(record.declared_bytes + 1)
        if len(payload) != record.declared_bytes:
            raise ObservationError()
        for i, digest in record.received.items():
            start = i * record.chunk_bytes
            if sha256_hex(payload[start : start + record.chunk_bytes]) != digest:
                raise ObservationError()
        decode_observation(payload)
    except (OSError, ObservationError):
        raise ReceiveError(
            "observation.invalid",
            "Observation validation failed. No graph changed. Abort and retry with a new scan.",
        ) from None


def _put(receiver: StagingReceiver, principal: str, **kwargs: Any) -> UploadRecord:
    record = receiver.status(principal=principal, upload_id=kwargs["upload_id"])
    index = kwargs["index"]
    expected = min(
        record.chunk_bytes, record.declared_bytes - index * record.chunk_bytes
    )
    if not (
        0 <= index < record.total_chunks
        and kwargs["declared_len"] == expected
        and len(kwargs["data_b64"]) == b64_encoded_len(expected)
    ):
        raise ReceiveError(
            "observation.chunk", "Chunk refused. Check the negotiated size and index."
        )
    if record.state is UploadState.SEALED:
        # The last response may have been lost. A byte-identical replay can be
        # acknowledged without mutating the sealed object, after revalidation.
        try:
            replay = base64.b64decode(kwargs["data_b64"], validate=True)
        except ValueError:
            replay = b""
        if (
            len(replay) == expected
            and sha256_hex(replay) == record.received[index] == kwargs["digest"]
        ):
            return record
        raise ReceiveError(
            "observation.chunk",
            "Sealed observation unchanged. Retry with the original bytes.",
        )
    return receiver.put_chunk(principal=principal, **kwargs)


def _stage(operation: str, principal: str, **kwargs: Any) -> dict[str, Any]:
    with _LOCK:
        receiver = StagingReceiver(state_dir() / "observation-staging")
        if operation == "begin":
            record = receiver.begin(principal=principal, **kwargs)
        else:
            receiver.sweep()
            if operation == "abort":
                record = receiver.abort(principal=principal, **kwargs)
            elif operation == "put":
                record = _put(receiver, principal, **kwargs)
            else:
                record = receiver.status(principal=principal, **kwargs)
        result = _record_json(record)
        result["observation_schema"] = OBSERVATION_VERSION
        if record.state is UploadState.SEALED:
            _validate(receiver, record)
            result["state"] = "VALIDATED"
        return result


class _ObservationTool(_StagingTool):
    def timeout_for(self, **_unused: object) -> int:
        return 60

    async def _run(self, operation: str, **kwargs: Any) -> str:
        self._guard()
        if "upload_id" in kwargs and not re.fullmatch(
            r"[a-f0-9]{32}", kwargs["upload_id"]
        ):
            raise McpToolRefusal(
                "No such upload. Begin a new observation.",
                code="snapshot.upload.not_found",
            )
        try:
            return self.render_json(
                await asyncio.to_thread(_stage, operation, _principal(), **kwargs)
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc

    def call_payload(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
        # Even identifiers and digests are caller-controlled until validation succeeds.
        return {
            key: kwargs[key]
            for key in ("index", "declared_len", "declared_bytes")
            if type(kwargs.get(key)) is int
        }


class BeginProjectObservationTool(_ObservationTool):
    name = "begin_project_observation"
    title = "Begin Project Observation"
    scope = ToolScope.NAMESPACED
    description = (
        "Reserve a metadata upload for an operator using menhir sync --send-observation. "
        "Validation does not publish a graph. Never fall back to a source archive."
    )

    async def endpoint(
        self,
        project_key: str,
        declared_bytes: int,
        schema: int,
        chunk_bytes: int | None = None,
        namespace: str = "",
    ) -> str:
        """Use the returned upload ID and negotiated chunk size.

        Args:
            project_key: Opaque quota key of 1–128 ASCII letters, digits, underscores or hyphens.
            declared_bytes: Exact payload length in bytes, up to 32 MiB.
            schema: Required observation version, currently 1.
            chunk_bytes: Optional chunk size up to 2 MiB, at most 4096 chunks per observation.
            namespace: Empty uses the configured namespace. Grants no publication rights.
        """
        self._guard()
        if type(schema) is not int or schema != OBSERVATION_VERSION:
            raise McpToolRefusal(
                "Unsupported observation schema. Nothing reserved. Use v1.",
                code="observation.schema",
            )
        size = PROVISIONAL_LIMITS.chunk_bytes if chunk_bytes is None else chunk_bytes
        if not (
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", project_key)
            and 0 < declared_bytes <= MAX_OBSERVATION_BYTES
            and 0 < size <= PROVISIONAL_LIMITS.max_chunk_bytes
            and chunk_count(declared_bytes, size) <= MAX_OBSERVATION_CHUNKS
        ):
            raise McpToolRefusal(
                "Nothing reserved. Check the project key, payload size and chunk count.",
                code="observation.request",
            )
        return await self._run(
            "begin",
            project_key=project_key,
            declared_bytes=declared_bytes,
            chunk_bytes=size,
        )


class PutProjectObservationChunkTool(_ObservationTool):
    name = "put_project_observation_chunk"
    title = "Put Project Observation Chunk"
    scope = ToolScope.OBJECT
    description = "Transfer a chunk from the local scanner. Never synthesize bytes or send an archive."

    async def endpoint(
        self, upload_id: str, index: int, data_b64: str, declared_len: int, digest: str
    ) -> str:
        """The final chunk triggers validation of the complete observation.

        Args:
            upload_id: ID from begin_project_observation.
            index: Zero-based chunk number.
            data_b64: Standard base64 of the exact chunk bytes.
            declared_len: Decoded length at the negotiated size, except for the final remainder.
            digest: Lowercase hex SHA-256 of the decoded chunk.
        """
        return await self._run(
            "put",
            upload_id=upload_id,
            index=index,
            data_b64=data_b64,
            declared_len=declared_len,
            digest=digest,
        )


class GetProjectObservationStatusTool(_ObservationTool):
    name = "get_project_observation_status"
    title = "Get Project Observation Status"
    scope = ToolScope.OBJECT
    read_only_hint = True
    description = "Check observation validation or resume a transfer. Recheck after filling the first 64 missing chunks."

    async def endpoint(self, upload_id: str) -> str:
        """Args:
        upload_id: ID from begin_project_observation.
        """
        return await self._run("status", upload_id=upload_id)


class AbortProjectObservationTool(_ObservationTool):
    name = "abort_project_observation"
    title = "Abort Project Observation"
    scope = ToolScope.OBJECT
    destructive_hint = True
    description = "Cancel a metadata transfer or remove its staged bytes after validation. Safe to repeat."

    async def endpoint(self, upload_id: str) -> str:
        """Args:
        upload_id: ID from begin_project_observation.
        """
        return await self._run("abort", upload_id=upload_id)


OBSERVATION_STAGING_TOOLS = [
    BeginProjectObservationTool,
    PutProjectObservationChunkTool,
    GetProjectObservationStatusTool,
    AbortProjectObservationTool,
]
