"""P2A staging receive tools: begin / chunk / status / abort. Off by default.

Plan: ``.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`` (P2A).

These exist so the transport measurement runs against the REAL handler -- the same middleware,
auth, request parser and telemetry a release would use -- rather than against a proxy for it. An
`add_memory` padded-body probe cannot substitute: its schema validation, decoding, telemetry and
allocation all differ from the chunk path, which is the thing being sized.

**Three gates, not one.** Defence in depth here is cheap and the failure it prevents is a receive
surface nobody meant to expose:

1. `MENHIR_SNAPSHOT_RECEIVE_MODE` defaults to ``off``, and while it is off these classes are never
   registered -- so they are neither advertised nor invocable.
2. Every endpoint re-checks the mode at call time. Registration state is a process-start fact and
   this is a runtime one; a stale registration or a test harness holding an instance must still be
   refused.
3. Operator tier. The mode being on is an operator's decision, and so is using it.

**Owner decision (2026-09-16): these are advertised, not hidden.** Agents need to sync as part of
their workflow, so the descriptions guide rather than forbid: prefer `menhir sync`, call the tools
directly when it is not available, and never invent chunk bytes.

One consequence is deliberately left standing rather than quietly resolved: `required_tier` is
still `operator`, so a client holding only an agent key sees these tools and is refused when it
calls them. Advertising a tool the caller cannot use is its own kind of bad, and lowering the tier
is an authorization change rather than a visibility one -- it needs deciding on its own terms.

**Telemetry carries no content.** `call_payload` is overridden on the chunk tool to emit the
upload id, index, byte count and digest only. The default would record the arguments -- which on
this tool is the base64 of someone's source file -- into every telemetry row, which is exactly
what plan invariant 5 forbids.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any, TypeVar

from menhir.config.snapshot_mode import (
    SNAPSHOT_RECEIVE_MODE_ENV,
    snapshot_receive_mode,
)
from menhir.mcp.contracts import ToolScope
from menhir.mcp.service_access import get_mcp_session, get_pinned_namespace
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseJsonTool
from menhir.snapshot.receive import ReceiveError, StagingReceiver, UploadRecord

__all__ = [
    "SNAPSHOT_STAGING_TOOLS",
    "AbortProjectSnapshotTool",
    "BeginProjectSnapshotTool",
    "GetProjectSnapshotStatusTool",
    "PutProjectSnapshotChunkTool",
    "snapshot_receive_mode",
    "staging_enabled",
]

_DISABLED_MESSAGE = (
    "snapshot receive is disabled. It is an operator surface (plan P2A/P2B), enabled only by "
    f"setting {SNAPSHOT_RECEIVE_MODE_ENV}=receive on an operator instance."
)


def staging_enabled() -> bool:
    """Whether the receive tools may be registered and invoked.

    Asks the mode for the capability rather than comparing it to a name: every mode above OFF
    accepts uploads, and `shadow`/`write` must not have to be remembered here when P3 and P4
    introduce them.
    """
    return snapshot_receive_mode().accepts_uploads


def _staging_root():
    from menhir.infrastructure.paths import state_dir

    return state_dir() / "snapshot-staging"


def _receiver() -> StagingReceiver:
    """Built per call rather than cached.

    The receiver holds no connection and no in-memory state -- the record on disk is the
    authority (invariant 11) -- so a fresh instance is correct by construction and a cached one
    would be a second place for state to live.
    """
    return StagingReceiver(_staging_root())


def _swept_receiver() -> StagingReceiver:
    """A receiver whose idle/terminal uploads have just been swept.

    There is no background timer in this process, so the sweep runs on every operation (as the
    observation tools do), not only on `begin`: an upload idle past its TTL must not be
    revivable by a late chunk, and terminal bytes must not outlive their retention while only
    status calls arrive.
    """
    receiver = _receiver()
    receiver.sweep()
    return receiver


def _scope_namespace() -> str | None:
    """The caller's pinned namespace, or None when unpinned (then ownership alone applies).

    OBJECT tools cannot have the pin injected as an argument, so a pinned caller is held to
    uploads begun in its own namespace here.
    """
    return get_pinned_namespace() or None


_T = TypeVar("_T")

#: The receiver does synchronous directory scans, hashing and file writes. They run off the event
#: loop, but one at a time: until now the loop itself serialized them, and the receiver has no
#: locking of its own, so letting two run in parallel threads would be a new race.
_RECEIVER_LOCK = threading.Lock()


def _serialized(call: Callable[[], _T]) -> _T:
    with _RECEIVER_LOCK:
        return call()


async def _in_worker(call: Callable[[], _T]) -> _T:
    """Run a blocking receiver call on a worker thread, keeping the event loop free."""
    return await asyncio.to_thread(_serialized, call)


def _principal() -> str:
    """The authenticated caller an upload is bound to (invariant 2).

    Derived from the session, never from an argument: a caller-supplied principal is a claim to
    be someone, which is the one thing ownership may not be built on.
    """
    session = get_mcp_session()
    return f"{session.user_id}"


def _record_json(record: UploadRecord) -> dict[str, Any]:
    """The client-facing view: progress and identifiers, no content and no internal paths."""
    missing = record.missing
    return {
        "ok": True,
        "upload_id": record.upload_id,
        "state": record.state.value,
        "chunk_bytes": record.chunk_bytes,
        "total_chunks": record.total_chunks,
        "received_chunks": len(record.received),
        "received_bytes": record.received_bytes,
        "missing_chunks": missing[:64],
        "missing_count": len(missing),
        "failure_code": record.failure_code,
    }


class _StagingTool(BaseJsonTool):
    """Shared posture: operator tier, disabled unless the mode says otherwise."""

    oauth_scopes = ("menhir:admin",)
    required_tier = "operator"
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False

    def _guard(self) -> None:
        if not staging_enabled():
            raise McpToolRefusal(_DISABLED_MESSAGE, code="disabled")

    def _refuse(self, exc: ReceiveError) -> McpToolRefusal:
        return McpToolRefusal(str(exc), code=exc.code)


class BeginProjectSnapshotTool(_StagingTool):
    name = "begin_project_snapshot"
    scope = ToolScope.NAMESPACED
    title = "Begin Project Snapshot"
    description = (
        "Reserve an upload for a project snapshot bundle. Returns the upload id and the chunk "
        "size to use -- send chunks at THAT size, not a size of your own choosing. The snapshot "
        "is inert: nothing is extracted, scanned, or written to the graph, so a completed upload "
        "does not make the project searchable. Prefer running `menhir sync`, which builds the "
        "bundle and drives this; call these tools directly only when that is not available."
    )

    def timeout_for(self, **_unused: object) -> int:
        return 30

    async def endpoint(
        self,
        project_key: str,
        declared_bytes: int,
        chunk_bytes: int | None = None,
        namespace: str = "",
    ) -> str:
        """Reserve an upload and return its id, negotiated chunk size, and chunk count.

        Args:
            project_key: Opaque key grouping uploads for one project; used for the per-project
                concurrency cap. Not a project identity and never an authorization.
            declared_bytes: Size of the archive the caller intends to send. A claim used for the
                chunk plan and an early refusal; what actually lands is counted chunk by chunk.
            chunk_bytes: Optional chunk size, bounded by the server's hard ceiling.
            namespace: Silo the upload belongs to (a pinned client is forced to its own). Later
                chunk, status and abort calls from a pinned client reach only its own uploads.
        """
        self._guard()
        principal = _principal()
        try:
            record = await _in_worker(
                lambda: _receiver().begin(
                    principal=principal,
                    project_key=project_key,
                    declared_bytes=int(declared_bytes),
                    chunk_bytes=None if chunk_bytes is None else int(chunk_bytes),
                    namespace=namespace,
                )
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        return self.render_json(_record_json(record))


class PutProjectSnapshotChunkTool(_StagingTool):
    name = "put_project_snapshot_chunk"
    scope = ToolScope.OBJECT
    title = "Put Project Snapshot Chunk"
    description = (
        "Upload one base64 chunk of a snapshot bundle, at the chunk size `begin_project_snapshot` "
        "returned and at its zero-based index. **Never synthesize chunk content.** Every byte must "
        "come from a bundle built by the bundler: invented bytes produce a snapshot that does not "
        "correspond to any real repository, and the server cannot tell the difference."
    )

    def timeout_for(self, **_unused: object) -> int:
        return 60

    def call_payload(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
        """Telemetry payload: identifiers and sizes only (invariant 5).

        The default records the call's arguments, and one of this tool's arguments is the base64
        of a user's source file. That would put source content into every telemetry row, which is
        the single most expensive way to violate the invariant -- silently, at volume, in a store
        nobody reads until they need it.
        """
        return {
            "upload_id": kwargs.get("upload_id"),
            "index": kwargs.get("index"),
            "declared_len": kwargs.get("declared_len"),
            "digest": kwargs.get("digest"),
        }

    async def endpoint(
        self,
        upload_id: str,
        index: int,
        data_b64: str,
        declared_len: int,
        digest: str,
    ) -> str:
        """Accept one chunk at a zero-based index.

        Args:
            upload_id: The upload this chunk belongs to.
            index: Zero-based chunk index.
            data_b64: Standard base64 of the chunk's bytes.
            declared_len: Decoded length, checked before the decode and again after it.
            digest: SHA-256 of the decoded bytes, lowercase hex.
        """
        self._guard()
        principal = _principal()
        scope = _scope_namespace()
        try:
            record = await _in_worker(
                lambda: _swept_receiver().put_chunk(
                    upload_id=upload_id,
                    principal=principal,
                    namespace=scope,
                    index=int(index),
                    data_b64=data_b64,
                    declared_len=int(declared_len),
                    digest=digest,
                )
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        return self.render_json(_record_json(record))


class GetProjectSnapshotStatusTool(_StagingTool):
    name = "get_project_snapshot_status"
    scope = ToolScope.OBJECT
    title = "Get Project Snapshot Status"
    read_only_hint = True
    description = "Report an upload's state, progress, and which chunks are still missing."

    def timeout_for(self, **_unused: object) -> int:
        return 15

    async def endpoint(self, upload_id: str) -> str:
        """Return state, received/missing chunks, and any sanitized failure code."""
        self._guard()
        principal = _principal()
        scope = _scope_namespace()
        try:
            record = await _in_worker(
                lambda: _swept_receiver().status(
                    upload_id=upload_id, principal=principal, namespace=scope
                )
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        return self.render_json(_record_json(record))


class AbortProjectSnapshotTool(_StagingTool):
    name = "abort_project_snapshot"
    scope = ToolScope.OBJECT
    title = "Abort Project Snapshot"
    destructive_hint = True
    description = "Cancel a staging upload and remove its staged bytes. Idempotent."

    def timeout_for(self, **_unused: object) -> int:
        return 15

    async def endpoint(self, upload_id: str) -> str:
        """Cancel the upload and drop its bytes. Repeating this is not an error."""
        self._guard()
        principal = _principal()
        scope = _scope_namespace()
        try:
            record = await _in_worker(
                lambda: _swept_receiver().abort(
                    upload_id=upload_id, principal=principal, namespace=scope
                )
            )
        except ReceiveError as exc:
            raise self._refuse(exc) from exc
        return self.render_json(_record_json(record))


#: Registered only while the mode is `staging` -- see `register_all_tools`.
SNAPSHOT_STAGING_TOOLS = [
    BeginProjectSnapshotTool,
    PutProjectSnapshotChunkTool,
    GetProjectSnapshotStatusTool,
    AbortProjectSnapshotTool,
]
