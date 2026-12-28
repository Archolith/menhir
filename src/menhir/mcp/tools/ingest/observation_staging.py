"""Agent-tier observation staging (receive-mode gated). A validated upload cannot publish a graph.

The legacy archive protocol has no reliable way to negotiate a content type. Distinct
tool names and a separate receiver root prevent downgrades and cross-format resumes.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, replace
from typing import Any

import anyio

from menhir.infrastructure.finish_in_thread import finish_in_thread
from menhir.infrastructure.paths import state_dir
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.snapshot_staging import (
    _StagingTool,
    _principal,
    _record_json,
    _scope_namespace,
)
from menhir.snapshot.observation import (
    MAX_OBSERVATION_BYTES,
    MAX_OBSERVATION_CHUNKS,
    OBSERVATION_VERSION,
    ObservationError,
    decode_observation,
    observation_contract,
)
from menhir.snapshot.observation_envelope import (
    EnvelopeError,
    validate_envelope,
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

_Arg = str | int | dict[str, Any]

# Serialize sidecar updates and bound concurrent JSON expansion on this operator instance.
_LOCK = threading.Lock()


@dataclass(frozen=True)
class _ValidatedRecord(UploadRecord):
    """A SEALED record whose payload has been decoded exactly once.

    ``validated`` and ``validation_digest`` are persisted on the record so later
    status calls and byte-identical replays do not re-run ``decode_observation``.
    """

    validated: bool = False
    validation_digest: str | None = None

    def as_json(self) -> dict[str, Any]:
        data = super().as_json()
        data["validated"] = self.validated
        data["validation_digest"] = self.validation_digest
        return data


def _read_validation_marker(receiver: StagingReceiver, record: UploadRecord) -> tuple[bool, str | None]:
    """Read the persisted validation verdict from the record JSON.

    The receiver itself parses ``UploadRecord`` and intentionally ignores these
    extra fields, so this helper reads the sidecar record directly.
    """
    path = receiver.root / record.upload_id / "record.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None
    if not isinstance(raw, dict):
        return False, None
    digest = raw.get("validation_digest")
    return raw.get("validated") is True, digest if type(digest) is str else None


def _check_blob_integrity(record: UploadRecord, payload: bytes) -> None:
    """Cheap re-verification of staged bytes against the stored chunk digests."""
    if len(payload) != record.declared_bytes:
        raise ObservationError()
    for i, digest in record.received.items():
        start = i * record.chunk_bytes
        if sha256_hex(payload[start : start + record.chunk_bytes]) != digest:
            raise ObservationError()


def _read_blob(receiver: StagingReceiver, record: UploadRecord) -> bytes:
    with (receiver.root / record.upload_id / "blob").open("rb") as stream:
        return stream.read(record.declared_bytes + 1)


def _fail_sealed_record(receiver: StagingReceiver, record: UploadRecord) -> None:
    """Rewrite a sealed-but-invalid record as FAILED and drop its blob immediately."""
    failed = replace(
        record,
        state=UploadState.FAILED,
        failure_code="observation.invalid",
        apply=None,
        updated_at=time.time(),
    )
    receiver.write_record(failed)
    receiver.drop_blob(record.upload_id)


def _record_with_apply(
    record: UploadRecord,
    *,
    apply: dict[str, Any] | None,
    validated: bool,
    validation_digest: str | None,
    updated_at: float,
) -> _ValidatedRecord:
    """Rebuild a record carrying its validation marker and a new apply verdict."""
    return _ValidatedRecord(
        upload_id=record.upload_id,
        principal=record.principal,
        project_key=record.project_key,
        state=record.state,
        declared_bytes=record.declared_bytes,
        chunk_bytes=record.chunk_bytes,
        total_chunks=record.total_chunks,
        created_at=record.created_at,
        updated_at=updated_at,
        received=record.received,
        received_bytes=record.received_bytes,
        failure_code=record.failure_code,
        envelope=record.envelope,
        apply=apply,
        namespace=record.namespace,
        validated=validated,
        validation_digest=validation_digest,
    )


def _owns_claim(record: UploadRecord, claim: float) -> bool:
    """True when ``record`` still carries exactly the `applying` marker ``claim`` wrote."""
    apply = record.apply or {}
    return apply.get("status") == "applying" and apply.get("started_at") == claim


def _validate_sealed_payload(
    receiver: StagingReceiver, record: UploadRecord, *, decode: bool = True
) -> tuple[bytes | None, ReceiveError | None, str | None]:
    """Decode the sealed payload outside the lock.

    Returns ``(payload, None, digest)`` on success or ``(None, error, None)`` on
    refusal. The caller re-takes the lock to write the verdict and re-checks the
    record state before mutating anything.
    """
    try:
        payload = _read_blob(receiver, record)
        _check_blob_integrity(record, payload)
        if decode:
            decode_observation(payload)
        return payload, None, sha256_hex(payload)
    except ObservationError as exc:
        if str(exc) == "observation.secret":
            # #814 round 9: say what is wrong, not "upgrade the scanner", which would not help.
            return None, ReceiveError("observation.secret", _SECRET_REFUSAL), None
        return None, _invalid_payload_error(), None
    except OSError:
        return None, _invalid_payload_error(), None


_SECRET_REFUSAL = (
    "Observation contains text that looks like a credential, so it was not accepted and no graph "
    "changed. Remove it from the source, or send with Menhir's scanner, which replaces such text "
    "before sending."
)


def _invalid_payload_error() -> ReceiveError:
    return ReceiveError(
        "observation.invalid",
        "Observation validation failed. The payload was not produced by a compatible "
        "scanner; upgrade the scanner (update menhir or archolith-menhir-scanner) to "
        "match this server and re-scan. No graph changed.",
    )


def _put(
    receiver: StagingReceiver, principal: str, scope: str | None, **kwargs: _Arg
) -> UploadRecord:
    record = receiver.status(
        principal=principal, namespace=scope, upload_id=kwargs["upload_id"]
    )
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
    return receiver.put_chunk(principal=principal, namespace=scope, **kwargs)


def _needs_validation(record: UploadRecord) -> bool:
    # Apply owns the bytes from claim through completion. A terminal verdict
    # intentionally outlives the blob, including on a replay of the last chunk.
    return record.state is UploadState.SEALED and not record.apply


def _stage(
    operation: str, principal: str, scope: str | None = None, **kwargs: _Arg
) -> dict[str, Any]:
    with _LOCK:
        receiver = StagingReceiver(state_dir() / "observation-staging")
        if operation == "begin":
            record = receiver.begin(
                principal=principal,
                project_key=kwargs["project_key"],
                declared_bytes=kwargs["declared_bytes"],
                chunk_bytes=kwargs["chunk_bytes"],
                envelope=kwargs.get("envelope"),
                namespace=str(kwargs.get("namespace") or ""),
            )
            needs_validation = False
        else:
            receiver.sweep()
            if operation == "abort":
                # Use the same lock as _apply_begin. Once claimed, only apply
                # can decide whether the upload is retryable or complete.
                current = receiver.status(principal=principal, namespace=scope, **kwargs)
                if (current.apply or {}).get("status") == "applying":
                    raise ReceiveError(
                        "observation.apply_in_progress",
                        "Cannot abort during publication. Retry apply after it finishes.",
                    )
                if current.apply:
                    raise ReceiveError(
                        "observation.apply_finished",
                        "Cannot abort a completed observation. Repeat apply for its saved result.",
                    )
                record = receiver.abort(principal=principal, namespace=scope, **kwargs)
                needs_validation = False
            elif operation == "put":
                record = _put(receiver, principal, scope, **kwargs)
                needs_validation = _needs_validation(record)
            else:
                record = receiver.status(principal=principal, namespace=scope, **kwargs)
                needs_validation = _needs_validation(record)
            already_validated = needs_validation and _read_validation_marker(receiver, record)[0]

    payload_digest: str | None = None
    validation_error: ReceiveError | None = None
    if needs_validation:
        # Decode outside the process-global lock: a 32 MiB decode can allocate
        # hundreds of megabytes and must not block every other observation call.
        # The verdict is written below after re-taking the lock and re-checking
        # the record state, so a concurrent abort or expiry cannot resurrect a
        # terminal upload.
        _, validation_error, payload_digest = _validate_sealed_payload(
            receiver, record, decode=not already_validated
        )

    if validation_error is not None:
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            record = receiver.status(principal=principal, namespace=scope, upload_id=record.upload_id)
            # Apply may have completed while validation was reading the blob.
            if _needs_validation(record):
                _fail_sealed_record(receiver, record)
                raise validation_error from None
            if not record.apply:
                raise validation_error from None

    elif needs_validation and not already_validated:
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            record = receiver.status(principal=principal, namespace=scope, upload_id=record.upload_id)
            if _needs_validation(record) and not _read_validation_marker(receiver, record)[0]:
                record = _ValidatedRecord(
                    **record.__dict__,  # type: ignore[arg-type]
                    validated=True,
                    validation_digest=payload_digest,
                )
                receiver.write_record(record)

    result = _record_json(record)
    result["observation_schema"] = OBSERVATION_VERSION
    if record.state is UploadState.SEALED:
        result["state"] = "VALIDATED"
    return result


async def _wait_for_worker(worker: asyncio.Task[dict[str, Any]]) -> dict[str, Any]:
    """Wait for a dispatched apply worker even when the requesting call is cancelled.

    The worker owns the claim until it stores an outcome, so a cancelled caller still
    waits for it: unlocking earlier would let a retry publish the same observation twice.
    """
    cancelled: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not worker.done():
            try:
                await asyncio.wait({worker})
            except asyncio.CancelledError as exc:
                cancelled = exc
    if cancelled is not None and (error := worker.exception()) is not None:
        raise cancelled from error
    if cancelled is not None:
        raise cancelled
    if (error := worker.exception()) is not None:
        raise error
    return worker.result()


class _ObservationTool(_StagingTool):
    # Agent tier: a remote client with a client token or OAuth grant publishes its own scan.
    # The snapshot (source-archive) staging tools stay operator. Publication is still gated by
    # the receive-mode env, the hosted-repository allowlist and the P3 order/ownership guards.
    required_tier = "agent"
    oauth_scopes = ("menhir:write",)

    def timeout_for(self, **_unused: object) -> int:
        return 60

    async def _run(self, operation: str, **kwargs: _Arg) -> str:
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
                await asyncio.to_thread(
                    _stage, operation, _principal(), _scope_namespace(), **kwargs
                )
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc

    def call_payload(self, *_args: object, **kwargs: _Arg) -> dict[str, Any]:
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
        scanner: int,
        policy: int,
        languages: str,
        host_label: str,
        root_path: str,
        scan_started_at: int,
        name: str | None = None,
        chunk_bytes: int | None = None,
        namespace: str = "",
    ) -> str:
        """Use the returned upload ID and negotiated chunk size.

        Args:
            project_key: Opaque quota key of 1–128 ASCII letters, digits, underscores or hyphens.
            declared_bytes: Exact payload length in bytes, up to 32 MiB.
            schema: Required observation version, currently 1.
            scanner: Required scanner schema version from observation_contract().
            policy: Required bundle policy version from observation_contract().
            languages: Required language-set digest from observation_contract().
            host_label: Remote host label validated by ``remote_host``.
            root_path: Client scan root, validated before anything is reserved.
            scan_started_at: Positive integer scan start time, in nanoseconds.
            name: Optional observation name; defaults to the last component of root_path.
            chunk_bytes: Optional chunk size up to 2 MiB, at most 4096 chunks per observation.
            namespace: Empty uses the configured namespace. Grants no publication rights.
        """
        self._guard()
        contract = observation_contract()
        if type(schema) is not int or schema != contract["schema"]:
            raise McpToolRefusal(
                "Unsupported observation schema. Nothing reserved. Use v1.",
                code="observation.schema",
            )
        if type(scanner) is not int or scanner != contract["scanner"]:
            raise McpToolRefusal(
                f"Server expects scanner {contract['scanner']}. Upgrade the scanner "
                "(update menhir or archolith-menhir-scanner) to match this server; "
                "re-scanning with the same version cannot succeed.",
                code="observation.scanner_version",
            )
        if type(policy) is not int or policy != contract["policy"]:
            raise McpToolRefusal(
                f"Server expects policy {contract['policy']}. Upgrade the scanner "
                "(update menhir or archolith-menhir-scanner) to match this server; "
                "re-scanning with the same version cannot succeed.",
                code="observation.policy_version",
            )
        if type(languages) is not str or languages != contract["languages"]:
            raise McpToolRefusal(
                f"Server expects languages digest {contract['languages']}. Upgrade the scanner "
                "(update menhir or archolith-menhir-scanner) to match this server; "
                "re-scanning with the same version cannot succeed.",
                code="observation.languages",
            )
        try:
            envelope = validate_envelope(host_label, root_path, scan_started_at, name)
        except EnvelopeError as exc:
            raise McpToolRefusal(str(exc), code=exc.code) from None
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
            envelope=asdict(envelope),
            namespace=namespace,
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
    # Not read-only: status sweeps the staging root, which can rewrite records to EXPIRED and
    # delete terminal blobs, so clients must not auto-approve it as a read-only tool.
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
    description = "Cancel a metadata transfer before publication starts. Safe to repeat after cancellation."

    async def endpoint(self, upload_id: str) -> str:
        """Args:
            upload_id: ID from begin_project_observation.
        """
        return await self._run("abort", upload_id=upload_id)


class ApplyProjectObservationTool(_ObservationTool):
    name = "apply_project_observation"
    title = "Apply Project Observation"
    scope = ToolScope.OBJECT
    description = (
        "Apply a validated observation to the project graph. Idempotent per upload: "
        "repeating the call returns the stored outcome without applying again."
    )

    def _apply_begin(
        self, upload_id: str, principal: str, scope: str | None
    ) -> dict[str, Any]:
        """Claim a validated upload for apply, or return its stored verdict.

        Runs under `_LOCK`: sweeps, loads the owned record, honours a stored
        applied/refused verdict without writing, refuses a concurrent apply,
        and otherwise requires a SEALED, validated upload with an envelope
        before marking it `applying` and handing back its envelope, bytes and
        the `claim` token that proves this attempt wrote that marker.
        """
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            receiver.sweep()
            record = receiver.status(principal=principal, namespace=scope, upload_id=upload_id)
            apply = record.apply or {}
            status = apply.get("status")
            if status in ("applied", "refused"):
                result = apply.get("result")
                if isinstance(result, dict):
                    return {"stored": result}
                raise ReceiveError(
                    "observation.not_validated",
                    "Observation has no stored apply result. Begin a new observation.",
                )
            if status == "applying":
                raise ReceiveError(
                    "observation.apply_in_progress",
                    "Observation apply is already in progress. Retry after it finishes.",
                )
            if record.state is not UploadState.SEALED:
                raise ReceiveError(
                    "snapshot.upload.wrong_state", f"upload is {record.state.value}"
                )
            envelope = record.envelope
            if not envelope or not all(
                key in envelope
                for key in ("host_label", "root_path", "name", "scan_started_at")
            ):
                raise ReceiveError(
                    "observation.not_validated",
                    "Observation has not been validated. "
                    "Upload and validate it before applying.",
                )
            try:
                blob = _read_blob(receiver, record)
            except OSError:
                raise ReceiveError(
                    "observation.not_validated",
                    "Observation has not been validated. "
                    "Upload and validate it before applying.",
                ) from None
            validated, digest = _read_validation_marker(receiver, record)
            if not validated or digest is None or digest != sha256_hex(blob):
                raise ReceiveError(
                    "observation.not_validated",
                    "Observation has not been validated. "
                    "Upload and validate it before applying.",
                )
            now = time.time()
            receiver.write_record(
                _record_with_apply(
                    record,
                    apply={"status": "applying", "started_at": now},
                    validated=True,
                    validation_digest=digest,
                    updated_at=now,
                )
            )
            return {"envelope": envelope, "blob": blob, "claim": now}

    def _apply_finish(
        self, upload_id: str, principal: str, scope: str | None, result: dict[str, Any]
    ) -> None:
        """Store the apply verdict and drop the staged bytes, under `_LOCK`."""
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            record = receiver.status(principal=principal, namespace=scope, upload_id=upload_id)
            validated, digest = _read_validation_marker(receiver, record)
            status = "applied" if result.get("applied") else "refused"
            receiver.write_record(
                _record_with_apply(
                    record,
                    apply={"status": status, "result": result},
                    validated=validated,
                    validation_digest=digest,
                    updated_at=time.time(),
                )
            )
            receiver.drop_blob(upload_id)

    def _apply_clear(
        self, upload_id: str, principal: str, scope: str | None, claim: float
    ) -> None:
        """Unlock the claim this attempt wrote, leaving the blob for a retry.

        A marker that already records an outcome, or that another attempt wrote, is not
        ours to unlock: an apply that may have been published must stay locked.
        """
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            try:
                record = receiver.status(
                    principal=principal, namespace=scope, upload_id=upload_id
                )
            except ReceiveError:
                return
            if not _owns_claim(record, claim):
                return
            validated, digest = _read_validation_marker(receiver, record)
            receiver.write_record(
                _record_with_apply(
                    record,
                    apply=None,
                    validated=validated,
                    validation_digest=digest,
                    updated_at=time.time(),
                )
            )

    def _apply_fail_invalid(
        self, upload_id: str, principal: str, scope: str | None, claim: float
    ) -> None:
        """Fail our claimed upload if its bytes no longer decode, under `_LOCK`."""
        with _LOCK:
            receiver = StagingReceiver(state_dir() / "observation-staging")
            try:
                record = receiver.status(
                    principal=principal, namespace=scope, upload_id=upload_id
                )
            except ReceiveError:
                return
            if record.state is UploadState.SEALED and _owns_claim(record, claim):
                _fail_sealed_record(receiver, record)

    def _render_result(self, upload_id: str, result: dict[str, Any]) -> str:
        """Success JSON for an applied verdict; a refusal for any other."""
        if result.get("applied"):
            return self.render_json(
                {
                    "ok": True,
                    "upload_id": upload_id,
                    "applied": True,
                    "outcome": result.get("outcome"),
                    "project_id": result.get("project_id"),
                    "scan_generation": result.get("scan_generation"),
                }
            )
        raise McpToolRefusal(
            str(result.get("message") or "Observation refused."),
            code=str(result.get("code") or "observation.refused"),
        )

    async def _apply_decode(
        self, upload_id: str, principal: str, scope: str | None, claim: float, blob: bytes
    ) -> dict[str, Any]:
        """Decode the claimed bytes off the loop, unwinding the claim if that fails.

        A cancellation is honoured only after the decode thread returns, and no backend
        is dispatched for it: only our own claim is cleared, so the client's retry can
        still apply the upload exactly once.
        """
        try:
            await anyio.lowlevel.checkpoint_if_cancelled()
            observation, cancelled = await finish_in_thread(decode_observation, blob)
            await anyio.lowlevel.checkpoint_if_cancelled()
        except ObservationError as exc:
            await finish_in_thread(
                self._apply_fail_invalid, upload_id, principal, scope, claim
            )
            if str(exc) == "observation.secret":
                # #814. Menhir's scanner removes these before sending, and begin already refused
                # older scanner and policy versions, so this sender did not redact.
                raise McpToolRefusal(_SECRET_REFUSAL, code="observation.secret") from None
            raise McpToolRefusal(
                "Observation is invalid. "
                "Re-scan with a compatible scanner; no graph changed.",
                code="observation.invalid",
            ) from None
        except BaseException:
            await finish_in_thread(self._apply_clear, upload_id, principal, scope, claim)
            raise
        if cancelled is not None:
            await finish_in_thread(self._apply_clear, upload_id, principal, scope, claim)
            raise cancelled
        return observation

    async def _apply_worker(
        self,
        upload_id: str,
        principal: str,
        scope: str | None,
        claim: float,
        observation: dict[str, Any],
        envelope: dict[str, Any],
    ) -> dict[str, Any]:
        """Publish the observation once, then store its verdict and drop the bytes.

        This worker owns the claim from dispatch until the outcome is written, so it runs
        to completion even if the requesting call is cancelled: a cancellation cannot tell
        whether the backend published, and unlocking would allow a duplicate apply.
        """
        try:
            result = await self.get_backend().apply_project_observation(
                observation,
                host_label=envelope["host_label"],
                root_path=envelope["root_path"],
                name=envelope["name"],
                scan_started_at=envelope["scan_started_at"],
                principal=principal,
                upload_id=upload_id,
            )
        except Exception:
            await finish_in_thread(self._apply_clear, upload_id, principal, scope, claim)
            raise
        try:
            await finish_in_thread(self._apply_finish, upload_id, principal, scope, result)
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        return result

    async def endpoint(self, upload_id: str) -> str:
        """Apply a validated observation. Repeating returns the stored outcome.

        Args:
            upload_id: ID from `begin_project_observation`, after validation.
        """
        self._guard()
        if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
            raise McpToolRefusal(
                "No such upload. Begin a new observation.",
                code="snapshot.upload.not_found",
            )
        principal = _principal()
        scope = _scope_namespace()
        try:
            begin, cancelled = await finish_in_thread(
                self._apply_begin, upload_id, principal, scope
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        stored = begin.get("stored")
        if isinstance(stored, dict):
            if cancelled is not None:
                raise cancelled
            return self._render_result(upload_id, stored)
        claim = begin["claim"]
        if cancelled is not None:
            # The claim landed while we were cancelled and nothing was dispatched for it.
            await finish_in_thread(self._apply_clear, upload_id, principal, scope, claim)
            raise cancelled
        observation = await self._apply_decode(upload_id, principal, scope, claim, begin["blob"])
        worker = asyncio.create_task(
            self._apply_worker(upload_id, principal, scope, claim, observation, begin["envelope"])
        )
        result = await _wait_for_worker(worker)
        return self._render_result(upload_id, result)


OBSERVATION_STAGING_TOOLS = [
    BeginProjectObservationTool,
    PutProjectObservationChunkTool,
    GetProjectObservationStatusTool,
    AbortProjectObservationTool,
    ApplyProjectObservationTool,
]

