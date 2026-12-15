"""P2A staging receiver: accept bundle chunks, reach SEALED, and touch nothing else.

Plan: ``.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`` (P2A -- real-handler transport
measurement, staging only).

**This exists to be measured, not to serve users.** It runs the real begin/chunk/status/abort path
so P2A can time and size the actual handler, and it stops there: it never extracts an archive,
never reads a manifest, never touches the graph. P2B adds the durable SQLite store, commit, and
the registered feature mode; P3 adds extraction. Anything here that reaches further is a bug.

Five properties carry the weight, and each is a plan invariant rather than a preference:

**Ownership is bound at creation and re-checked at load (invariant 2).** The upload id is an
opaque token, but a token is not authorization: every later call re-derives the owner from the
stored record and compares. A caller who guesses an id gets the same answer as a caller who
supplies a stale one -- not found.

**Limits are enforced before allocation and again after decode (invariant 6).** The declared
length is checked before any buffer is made, and the decoded length is checked again afterwards,
because the declaration is the caller's claim and the decode is the fact.

**Nothing derived from content is written down (invariant 5).** No path, no chunk bytes, no
decoded text reaches a record, an error, or a log line. Records hold ids, counts, digests and
timestamps; that is the whole vocabulary.

**State is durable and never inferred from a directory (invariant 11).** The record is the
authority. A blob with no record is garbage to reclaim, a record with no blob is FAILED, and a
restart mid-upload resumes from the record rather than from what happens to be on disk. P2A uses
one JSON sidecar per upload instead of the SQLite store P2B specifies -- enough to survive a
restart, and deliberately not the production store.

**A conflicting replay fails the upload.** An exact replay of a chunk is a no-op, because a retry
after a dropped response is normal. The same index arriving with a DIFFERENT digest is not a
retry: it means the client and the server disagree about what is being uploaded, and continuing
would assemble bytes neither of them chose.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any

from menhir.snapshot.protocol import (
    PROVISIONAL_LIMITS,
    BundleFormatError,
    SnapshotLimits,
    b64_encoded_len,
    chunk_count,
    sha256_hex,
)
from menhir.snapshot.receive_records import (
    ERR_CHUNK_CONFLICT,
    ERR_CHUNK_DIGEST,
    ERR_CHUNK_ENCODING,
    ERR_CHUNK_INDEX,
    ERR_CHUNK_LENGTH,
    ERR_DISK_BUDGET,
    ERR_NOT_FOUND,
    ERR_PRINCIPAL_BYTES,
    ERR_SIZE,
    ERR_STAGING_LOST,
    ERR_TOO_MANY_PER_PRINCIPAL,
    ERR_TOO_MANY_PER_PROJECT,
    ERR_WRONG_STATE,
    MAX_UPLOAD_CHUNKS,
    ReceiveError,
    StagingQuotas,
    UploadRecord,
    UploadState,
    is_upload_id,
)

__all__ = [
    "ReceiveError",
    "StagingQuotas",
    "StagingReceiver",
    "UploadRecord",
    "UploadState",
]


# A directory with no readable record is reclaimed only after this long without any write to it.
# A reservation completes in milliseconds; the grace is generous so a stalled writer survives,
# and a crashed one is still reclaimed within a minute (not tied to inactivity_ttl_s, which is
# hours and would keep real garbage in the disk budget).
ORPHAN_GRACE_S = 60.0
_VERIFY_READ_ATTEMPTS = 4
_VERIFY_READ_PAUSE_S = 0.02
_LOG = logging.getLogger(__name__)

# Per-upload serialisation of every read-modify-write on one record (put_chunk, abort, the sweep's
# expiry, a settled verdict). Striped over a fixed set so the lock table cannot grow with the
# number of uploads. In-process only: two workers on one staging root still rely on the
# reserve-then-verify protocol for quotas and on the terminal-state checks below for finality.
_LOCK_STRIPES = tuple(threading.RLock() for _ in range(64))


class StagingReceiver:
    """Filesystem-backed staging area for P2A.

    One directory per upload holding ``record.json`` (the authority) and ``blob`` (the bytes).
    ``clock`` is injectable because every TTL and retention test would otherwise have to sleep.
    """

    def __init__(
        self,
        root: Path,
        *,
        limits: SnapshotLimits = PROVISIONAL_LIMITS,
        quotas: StagingQuotas | None = None,
        clock: Any = time.time,
    ) -> None:
        self.root = Path(root)
        self.limits = limits
        self.quotas = quotas or StagingQuotas()
        self._clock = clock
        self.root.mkdir(parents=True, exist_ok=True)

    # -- storage layout ---------------------------------------------------------------------

    def _dir(self, upload_id: str) -> Path:
        # `upload_id` is server-minted hex; it never contains a separator. Rejecting anything
        # else keeps a caller-supplied id from selecting a path outside the staging root.
        if not upload_id or not all(c in "0123456789abcdef" for c in upload_id):
            raise ReceiveError(ERR_NOT_FOUND, "no such upload")
        return self.root / upload_id

    def _upload_lock(self, upload_id: str) -> AbstractContextManager[bool]:
        return _LOCK_STRIPES[hash((str(self.root), upload_id)) % len(_LOCK_STRIPES)]

    def _upload_dirs(self) -> list[Path]:
        """Staging-root entries that are upload directories; foreign names are not ours to read."""
        if not self.root.is_dir():
            return []
        return [c for c in sorted(self.root.iterdir()) if c.is_dir() and is_upload_id(c.name)]

    def write_record(self, record: UploadRecord) -> None:
        """Public atomic record write for callers that settle a verdict on a staged upload."""
        with self._upload_lock(record.upload_id):
            self._write_record(record)

    def drop_blob(self, upload_id: str) -> None:
        """Public blob removal for callers that settle a verdict on a staged upload."""
        with self._upload_lock(upload_id):
            self._drop_blob(upload_id)

    def _write_record(self, record: UploadRecord) -> None:
        """Write the record atomically: a torn record is indistinguishable from a lost one.

        Never creates the upload directory: only `begin` does, so a write that follows a sweep's
        removal cannot resurrect a deleted upload. The temp name is unique per write so two
        writers cannot interleave bytes in one file.
        """
        target = self._dir(record.upload_id)
        tmp = target / f"record.json.{secrets.token_hex(4)}.tmp"
        try:
            tmp.write_text(json.dumps(record.as_json(), sort_keys=True), encoding="utf-8")
            os.replace(tmp, target / "record.json")
        except FileNotFoundError:
            tmp.unlink(missing_ok=True)
            raise ReceiveError(ERR_NOT_FOUND, "no such upload") from None
        except OSError:
            tmp.unlink(missing_ok=True)
            raise

    def _read_record(self, upload_id: str) -> UploadRecord | None:
        path = self._dir(upload_id) / "record.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            return UploadRecord.from_json(raw)
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _load_owned(
        self, upload_id: str, principal: str, namespace: str | None = None
    ) -> UploadRecord:
        """Load and re-check ownership (invariant 2).

        A record owned by someone else reports NOT FOUND rather than forbidden: "this id exists
        but is not yours" is itself information, and an id is not a secret worth confirming.
        `namespace` is the caller's pinned namespace, or None when the caller is not pinned; a
        pinned caller sees only uploads begun in its own namespace.
        """
        record = self._read_record(upload_id)
        if record is None or record.principal != principal:
            raise ReceiveError(ERR_NOT_FOUND, "no such upload")
        if namespace is not None and record.namespace != namespace:
            raise ReceiveError(ERR_NOT_FOUND, "no such upload")
        return record

    def _load_live(
        self, upload_id: str, principal: str, namespace: str | None = None
    ) -> UploadRecord:
        """`_load_owned`, then enforce the inactivity TTL on this record.

        The sweep only runs when something calls it, so an idle upload past its TTL would
        otherwise keep accepting chunks until the next sweep. Caller holds the upload lock.
        """
        record = self._load_owned(upload_id, principal, namespace)
        return self._expire_if_idle(record, self._clock())

    def _expire_if_idle(self, record: UploadRecord, moment: float) -> UploadRecord:
        if (
            record.state is not UploadState.RECEIVING
            or moment - record.updated_at < self.quotas.inactivity_ttl_s
        ):
            return record
        expired = replace(record, state=UploadState.EXPIRED, updated_at=moment)
        self._write_record(expired)
        self._drop_blob(record.upload_id)
        return expired

    def _all_records(self) -> list[UploadRecord]:
        records = []
        for child in self._upload_dirs():
            record = self._read_record(child.name)
            if record is not None:
                records.append(record)
        return records

    def staged_bytes(self) -> int:
        """Bytes currently on disk under the staging root, records included."""
        total = 0
        for path in self.root.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    # -- operations -------------------------------------------------------------------------

    def begin(
        self, *, principal: str, project_key: str, declared_bytes: int,
        chunk_bytes: int | None = None, envelope: dict | None = None, namespace: str = "",
    ) -> UploadRecord:
        """Reserve an upload. Allocates a record and a quota slot, never the declared size.

        The declared size is a claim used to compute the chunk plan and to refuse an obviously
        impossible upload early. It is not trusted: what actually lands is counted chunk by chunk.
        """
        now = self._clock()
        self.sweep(now=now)

        if declared_bytes < 0 or declared_bytes > self.limits.max_compressed_bytes:
            raise ReceiveError(
                ERR_SIZE,
                f"declared size must be between 0 and {self.limits.max_compressed_bytes} bytes",
            )
        negotiated = self.limits.chunk_bytes if chunk_bytes is None else chunk_bytes
        if negotiated <= 0 or negotiated > self.limits.max_chunk_bytes:
            raise ReceiveError(
                ERR_SIZE, f"chunk size must be between 1 and {self.limits.max_chunk_bytes} bytes"
            )
        if chunk_count(declared_bytes, negotiated) > MAX_UPLOAD_CHUNKS:
            raise ReceiveError(
                ERR_SIZE,
                f"chunk size {negotiated} would need more than {MAX_UPLOAD_CHUNKS} chunks; "
                "use a larger chunk size",
            )

        # Refuse ahead of exhaustion, counting what this upload could add rather than only what
        # is already there: admitting it and discovering the wall mid-transfer wastes the whole
        # upload and leaves the staging area full. This pre-check is an optimisation -- it keeps
        # an obviously impossible upload from ever touching the disk -- and NOT the enforcement.
        # Enforcement is `_verify_reservation` below, because a check performed before the write
        # cannot bind a concurrent writer that has not written yet.
        if self.staged_bytes() + declared_bytes > self.quotas.disk_budget_bytes:
            raise ReceiveError(ERR_DISK_BUDGET, "staging disk budget exhausted; retry later")
        held = self._all_records()
        if sum(self._held_bytes(r) for r in held) + declared_bytes > self.quotas.disk_budget_bytes:
            raise ReceiveError(ERR_DISK_BUDGET, "staging disk budget exhausted; retry later")
        if (
            sum(self._held_bytes(r) for r in held if r.principal == principal) + declared_bytes
            > self.quotas.principal_cap_bytes
        ):
            raise ReceiveError(ERR_PRINCIPAL_BYTES, self._principal_bytes_message())

        total_chunks = chunk_count(declared_bytes, negotiated)
        record = UploadRecord(
            upload_id=self._claim_upload_dir(),
            principal=principal,
            project_key=project_key,
            # A zero-byte upload has no chunk to wait for: it is complete the moment it exists.
            state=UploadState.SEALED if total_chunks == 0 else UploadState.RECEIVING,
            declared_bytes=declared_bytes,
            chunk_bytes=negotiated,
            total_chunks=total_chunks,
            created_at=now,
            updated_at=now,
            envelope=envelope,
            namespace=namespace.strip(),
        )
        # Reserve FIRST, then verify. Counting the directory and then writing is a check-then-act:
        # two processes on one staging root -- a second uvicorn worker, a second replica, or a
        # future threadpool dispatch -- both read "one slot free" and both take it, and every quota
        # here becomes advisory. Writing first makes the reservation durable and visible to every
        # other process before this one decides whether it may keep it.
        self._write_record(record)
        (self._dir(record.upload_id) / "blob").touch()
        try:
            self._verify_reservation(record)
        except ReceiveError:
            # Back out our own reservation only. A racer that crashes between the write and this
            # verification leaves a RECEIVING record, which the inactivity TTL already reclaims --
            # the same path as any abandoned upload, so this adds no new class of leak. That is
            # the reason for reserve-then-verify rather than a lock file: a crashed lock holder
            # would block every future begin until someone noticed.
            self._remove(record.upload_id)
            raise
        return record

    def _claim_upload_dir(self) -> str:
        """Mint an upload id and create its directory exclusively.

        `mkdir` without `exist_ok` is the claim: an id that is already taken (a repeated random
        value, however unlikely) is retried instead of silently overwriting that upload's record.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        for _ in range(8):
            upload_id = secrets.token_hex(16)
            try:
                (self.root / upload_id).mkdir()
            except FileExistsError:
                continue
            return upload_id
        raise ReceiveError(ERR_DISK_BUDGET, "could not allocate an upload id; retry later")

    def _verify_reservation(self, record: UploadRecord) -> None:
        """Confirm the quotas still hold with this reservation counted, and back off if not.

        Counts EVERY active reservation, this one included. An earlier attempt counted only the
        records ordered before this one -- by `(created_at, upload_id)` -- so that two racers for
        one slot would reach opposite conclusions and exactly one would keep it. That is wrong,
        and the project-cap test caught it: `created_at` ties (a coarse clock, or a fake one), so a
        record admitted earlier in real time can sort AFTER this one, fall outside the prefix, and
        go uncounted. Ordering cannot stand in for admission order without a sequence number that
        does not exist here.

        Counting everything costs liveness and buys safety: under contention BOTH racers can see
        the same over-quota total and both back off, losing a slot that one of them could have
        had. For a quota that is the right trade -- the error is retriable and `begin` is cheap,
        whereas over-admitting means a disk budget that does not bound anything. It is also
        self-correcting: once both have withdrawn, the slot is free and either retry succeeds.
        """
        everything = self._records_for_verify()
        active = [r for r in everything if r.state is UploadState.RECEIVING]

        if (
            sum(1 for r in active if r.principal == record.principal)
            > self.quotas.max_receiving_per_principal
        ):
            raise ReceiveError(
                ERR_TOO_MANY_PER_PRINCIPAL,
                f"at most {self.quotas.max_receiving_per_principal} concurrent uploads per caller",
            )
        if (
            sum(1 for r in active if r.project_key == record.project_key)
            > self.quotas.max_receiving_per_project
        ):
            raise ReceiveError(
                ERR_TOO_MANY_PER_PROJECT,
                f"at most {self.quotas.max_receiving_per_project} concurrent uploads per project",
            )
        # Held bytes: a RECEIVING record's reservation, or the blob a sealed/failed/aborted record
        # still keeps on disk. A sealed upload is not "free" until apply or the sweep drops it.
        if (
            sum(self._held_bytes(r) for r in everything if r.principal == record.principal)
            > self.quotas.principal_cap_bytes
        ):
            raise ReceiveError(ERR_PRINCIPAL_BYTES, self._principal_bytes_message())
        if sum(self._held_bytes(r) for r in everything) > self.quotas.disk_budget_bytes:
            raise ReceiveError(ERR_DISK_BUDGET, "staging disk budget exhausted; retry later")

    def _read_record_strict(self, upload_id: str) -> UploadRecord | None:
        """Read a record for quota counting: None only when record.json is genuinely absent.

        A present-but-unreadable record is retried briefly (a Windows sharing violation or a
        scanner holding the file is transient) and then raises, so the caller fails closed
        instead of undercounting.
        """
        path = self._dir(upload_id) / "record.json"
        for attempt in range(_VERIFY_READ_ATTEMPTS):
            if attempt:
                time.sleep(_VERIFY_READ_PAUSE_S)
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                return UploadRecord.from_json(raw)
            except FileNotFoundError:
                if not path.exists():
                    return None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        raise ReceiveError(
            ERR_DISK_BUDGET, "staging records are temporarily unreadable; retry later"
        )

    def _records_for_verify(self) -> list[UploadRecord]:
        records = []
        for child in self._upload_dirs():
            # A directory with no record.json is a racer between mkdir and os.replace. Skipping
            # it is safe: that racer verifies only after its own os.replace, by which time OUR
            # record is already durable, so it counts us. Whichever of two racers verifies last
            # sees both, so they cannot both be admitted over a cap.
            record = self._read_record_strict(child.name)
            if record is not None:
                records.append(record)
        return records

    def _held_bytes(self, record: UploadRecord) -> int:
        """Bytes this record still holds: the reservation while RECEIVING, else its blob on disk."""
        if record.state is UploadState.RECEIVING:
            return record.declared_bytes
        try:
            return (self._dir(record.upload_id) / "blob").stat().st_size
        except (OSError, ReceiveError):
            return 0

    def _principal_bytes_message(self) -> str:
        return (
            f"at most {self.quotas.principal_cap_bytes} staged bytes per caller; "
            "apply or abort held uploads first"
        )

    def put_chunk(
        self, *, upload_id: str, principal: str, index: int, data_b64: str,
        declared_len: int, digest: str, namespace: str | None = None,
    ) -> UploadRecord:
        """Accept one chunk. Bounds are checked before the decode and again after it.

        The whole load-check-write runs under the upload's lock, so a sweep, an abort or another
        chunk cannot change the record between the state check and the write that follows it.
        """
        with self._upload_lock(upload_id):
            return self._put_chunk_locked(
                upload_id, principal, namespace, index, data_b64, declared_len, digest
            )

    def _decode_chunk(
        self, record: UploadRecord, index: int, data_b64: str, declared_len: int, digest: str
    ) -> bytes:
        """Check a chunk against the plan and its digest; return its decoded bytes.

        Every chunk must be exactly the planned size (the negotiated size, except the last, which
        is the remainder). That is what makes the accepted chunks sum to ``declared_bytes`` and
        keeps the upload within ``max_compressed_bytes``, which `begin` already bounded.
        """
        # Before allocation: the declared length alone can refuse an oversized chunk without
        # decoding a single byte of it. The protocol layer raises its own error type here, which
        # is re-wrapped so that every refusal leaving this class is a ReceiveError with a stable
        # code -- otherwise the tool layer above has two exception shapes to handle and will
        # eventually handle only one.
        try:
            self.limits.validate_chunk_bytes(declared_len)
        except BundleFormatError as exc:
            raise ReceiveError(ERR_CHUNK_LENGTH, "chunk exceeds the hard ceiling") from exc
        if declared_len > record.chunk_bytes:
            raise ReceiveError(
                ERR_CHUNK_LENGTH, f"chunk exceeds the negotiated {record.chunk_bytes} bytes"
            )
        expected = record.expected_chunk_len(index)
        if declared_len != expected:
            raise ReceiveError(ERR_CHUNK_LENGTH, f"chunk {index} must be exactly {expected} bytes")
        if len(data_b64) != b64_encoded_len(expected):
            raise ReceiveError(ERR_CHUNK_LENGTH, "encoded length does not match the declared length")

        try:
            data = base64.b64decode(data_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ReceiveError(ERR_CHUNK_ENCODING, "chunk is not valid base64") from exc

        # After decode: the declaration was a claim, this is the fact.
        if len(data) != declared_len:
            raise ReceiveError(ERR_CHUNK_LENGTH, "decoded length does not match the declared length")
        if sha256_hex(data) != digest:
            raise ReceiveError(ERR_CHUNK_DIGEST, "chunk digest does not match its bytes")
        return data

    def _put_chunk_locked(
        self, upload_id: str, principal: str, namespace: str | None, index: int,
        data_b64: str, declared_len: int, digest: str,
    ) -> UploadRecord:
        record = self._load_live(upload_id, principal, namespace)
        if record.state is not UploadState.RECEIVING:
            raise ReceiveError(ERR_WRONG_STATE, f"upload is {record.state.value}")
        if index < 0 or index >= record.total_chunks:
            raise ReceiveError(ERR_CHUNK_INDEX, f"index must be 0..{record.total_chunks - 1}")
        data = self._decode_chunk(record, index, data_b64, declared_len, digest)

        previous = record.received.get(index)
        if previous is not None:
            if previous == digest:
                # Exact replay: a retry after a dropped response is normal, so it is a no-op and
                # must not advance any counter.
                return record
            failed = replace(
                record,
                state=UploadState.FAILED,
                failure_code=ERR_CHUNK_CONFLICT,
                updated_at=self._clock(),
            )
            self._write_record(failed)
            # The bytes of a failed upload are unusable; holding them only fills the disk budget.
            self._drop_blob(upload_id)
            raise ReceiveError(
                ERR_CHUNK_CONFLICT,
                "this chunk was already received with different content; the upload is failed",
            )

        blob = self._dir(upload_id) / "blob"
        try:
            with open(blob, "r+b") as handle:
                handle.seek(index * record.chunk_bytes)
                handle.write(data)
        except OSError:
            # The record survived but its bytes are not writable. `begin` writes the record and
            # THEN creates the blob, so a crash between those two leaves exactly this; deletion or
            # a full disk produces it too. Both terminal states that drop bytes -- ABORTED and
            # EXPIRED -- are already refused by the state check above, so reaching here means the
            # record and its bytes genuinely disagree.
            #
            # FAILED rather than recreating the blob. Recreating looks like recovery and is
            # corruption when `received` is non-empty: those indices would become zero-filled
            # while the record still claims them, and the upload would SEAL over a bundle whose
            # chunk digests were never re-checked. Failing is durable, so `status` tells the truth
            # instead of every later chunk raising the same error again.
            #
            # The catch covers the write as well as the open deliberately: a chunk that was only
            # partly written leaves the blob in a state no digest in the record describes, which
            # is the same disagreement arriving by a different route.
            failed = replace(
                record,
                state=UploadState.FAILED,
                failure_code=ERR_STAGING_LOST,
                updated_at=self._clock(),
            )
            self._write_record(failed)
            raise ReceiveError(
                ERR_STAGING_LOST,
                "staged bytes for this upload are gone; begin a new upload",
            ) from None

        updated = replace(
            record,
            received={**record.received, index: digest},
            received_bytes=record.received_bytes + len(data),
            updated_at=self._clock(),
        )
        if updated.complete:
            updated = replace(updated, state=UploadState.SEALED)
        self._write_record(updated)
        return updated

    def status(
        self, *, upload_id: str, principal: str, namespace: str | None = None
    ) -> UploadRecord:
        with self._upload_lock(upload_id):
            return self._load_live(upload_id, principal, namespace)

    def abort(
        self, *, upload_id: str, principal: str, namespace: str | None = None
    ) -> UploadRecord:
        """Cancel an uncommitted upload and drop its bytes. Idempotent.

        A SEALED upload is still abortable here because P2A never hands it anywhere; once P2B's
        commit exists, a job past SEALED must complete or compensate instead. EXPIRED and FAILED
        are final: they are returned as they are, so an abort cannot relabel a failure or push
        back the retention clock.
        """
        with self._upload_lock(upload_id):
            record = self._load_live(upload_id, principal, namespace)
            if record.state in (UploadState.ABORTED, UploadState.EXPIRED, UploadState.FAILED):
                return record
            aborted = replace(record, state=UploadState.ABORTED, updated_at=self._clock())
            self._write_record(aborted)
            self._drop_blob(upload_id)
            return aborted

    def sweep(self, *, now: float | None = None) -> dict[str, int]:
        """Expire idle uploads and reclaim terminal ones. Safe to call on every operation.

        Returns counts only -- a sweep that named what it removed would put upload identifiers
        into whatever logs its caller keeps.
        """
        moment = self._clock() if now is None else now
        expired = 0
        reclaimed = 0
        for listed in self._all_records():
            try:
                outcome = self._sweep_one(listed.upload_id, moment)
            except ReceiveError:
                # Another worker's sweep removed it between our read and write: already gone.
                continue
            expired += outcome == "expired"
            reclaimed += outcome == "reclaimed"
        orphans = self._reclaim_orphans()
        return {"expired": expired, "reclaimed": reclaimed, "orphans": orphans}

    def _sweep_one(self, upload_id: str, moment: float) -> str:
        """Expire or reclaim one upload under its lock, judging the record as it is NOW.

        The listing the sweep walks is a snapshot; a chunk, abort or apply may have moved the
        record since. Re-reading under the lock means the decision is made on current state, so a
        record that just received a chunk is not expired on its stale `updated_at`.
        """
        with self._upload_lock(upload_id):
            record = self._read_record(upload_id)
            if record is None:
                return ""
            if record.state is UploadState.RECEIVING:
                if self._expire_if_idle(record, moment) is not record:
                    return "expired"
                return ""
            apply = record.apply or {}
            started = apply.get("started_at")
            if (
                apply.get("status") == "applying"
                and isinstance(started, (int, float))
                and not isinstance(started, bool)
                and moment - started < 3600
            ):
                # An apply is in flight: the backend may still be publishing this
                # observation, so the record and its bytes must survive.
                return ""
            if moment - record.updated_at >= self.quotas.terminal_retention_s:
                self._remove(upload_id)
                return "reclaimed"
            return ""

    def _reclaim_orphans(self) -> int:
        """Remove blobs with no readable record (invariant 11).

        A directory's existence is not state. Bytes whose record is missing or unparseable cannot
        be resumed, attributed to an owner, or counted against a quota, so they are garbage --
        and garbage that occupies the disk budget is how a staging area fills with nothing.
        """
        removed = 0
        # File mtimes are real wall-clock time, so age is judged against time.time(), not the
        # injected clock (a fake clock is not comparable to them). Tests age a directory with
        # os.utime.
        now = time.time()
        for child in self._upload_dirs():
            if self._read_record(child.name) is not None:
                continue
            # Unreadable now does not mean abandoned: a writer may be between mkdir and
            # os.replace, or a transient read error may hide a live record. Only a directory
            # whose newest mtime (itself and every entry) is older than the grace is garbage.
            if now - self._newest_mtime(child) < ORPHAN_GRACE_S:
                continue
            self._remove(child.name, validate=False)
            removed += 1
        return removed

    @staticmethod
    def _newest_mtime(directory: Path) -> float:
        newest = 0.0
        for path in [directory, *directory.rglob("*")]:
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                # Vanished or locked mid-scan: treat as just touched, so we keep it.
                return time.time()
        return newest

    def _drop_blob(self, upload_id: str) -> None:
        try:
            (self._dir(upload_id) / "blob").unlink(missing_ok=True)
        except OSError:
            # The record already says the bytes are not wanted; the terminal-retention sweep
            # retries the removal. Say so rather than leaving a blob nobody knows is there.
            _LOG.warning("staged blob could not be removed; the sweep will retry")

    def _remove(self, upload_id: str, *, validate: bool = True) -> None:
        target = self._dir(upload_id) if validate else self.root / upload_id
        paths = sorted(target.rglob("*"), reverse=True)
        # The blob goes before record.json, and record.json stays if anything else could not be
        # removed: a record that outlives its bytes is still counted against the quotas and is
        # retried by the next sweep, whereas the reverse leaves uncounted bytes with no record.
        paths.sort(key=lambda path: path.name.startswith("record.json"))
        leftover = False
        for child in paths:
            if leftover and child.name.startswith("record.json"):
                continue
            try:
                child.unlink() if child.is_file() else child.rmdir()
            except OSError:
                leftover = True
        try:
            target.rmdir()
        except OSError:
            pass
