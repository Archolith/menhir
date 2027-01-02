"""Run one extraction in a child process, and survive it however it ends.

Plan: `.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md` (P3).
Design: `.agent/plans/menhir-snapshot-p3-extraction-design-2026-09-17.md` (decision 1).

`extraction_writer` holds the rules. This holds the blast radius. A malformed archive that hangs or
crashes the ZIP parser becomes a failed job rather than a server outage, which is the whole reason
decision 1 chose a separate process over a thread.

**A killed child runs no cleanup.** The writer removes its root in an `except` clause, and SIGKILL
raises nothing -- so a child killed at its deadline leaves a half-written root behind and the
PARENT has to remove it. That is the counterexample this module exists for, and it is easy to miss
precisely because the in-process cleanup is already correct and already tested.

**Containment is not uniform across platforms, and that is stated rather than implied.** The
wall-clock deadline works everywhere. The memory ceiling uses `RLIMIT_AS`, which POSIX has and
Windows does not: on Windows a bundle can still exhaust memory, bounded only by the machine. Menhir
deploys on Linux, so the gap is a development-environment gap -- but a caller that believes the
ceiling is universal is believing something false.

**Failures cross the boundary as codes, never as tracebacks.** A traceback from a child that was
parsing attacker-chosen bytes is both useless to the caller and a place for those bytes to appear.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from menhir.snapshot.archive_plan import PlannedEntry, plan_archive
from menhir.snapshot.extraction_lease import ExtractionLease, LeaseStore
from menhir.snapshot.extraction_writer import (
    ERR_ROOT_EXISTS,
    ExtractionError,
    materialize,
)
from menhir.snapshot.protocol import PROVISIONAL_LIMITS, SnapshotLimits

__all__ = [
    "DEFAULT_MAX_STDERR_BYTES",
    "DEFAULT_MAX_STDOUT_BYTES",
    "ERR_WORKER_CRASHED",
    "ERR_WORKER_OUTPUT_TOO_LARGE",
    "ERR_WORKER_TIMEOUT",
    "ERR_WORKER_UNREADABLE",
    "WorkerOutcome",
    "run_extraction",
]

ERR_WORKER_TIMEOUT = "snapshot.extract.worker_timeout"
ERR_WORKER_CRASHED = "snapshot.extract.worker_crashed"
ERR_WORKER_UNREADABLE = "snapshot.extract.worker_unreadable_reply"
ERR_WORKER_OUTPUT_TOO_LARGE = "snapshot.extract.worker_output_too_large"

#: Wall-clock ceiling for one extraction. Generous against a real 64 MiB bundle and far short of
#: "a hung parser nobody notices until the disk fills".
DEFAULT_TIMEOUT_S = 300.0

#: Address-space ceiling for the child, POSIX only. 1 GiB is several times what streaming a
#: bundle to disk needs and well under what a bomb wants.
DEFAULT_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024

#: Maximum bytes the parent will buffer from the worker's stdout JSON reply.
#: A valid reply for 10,000 files with paths and SHA-256 digests is ~1-2 MiB; 16 MiB leaves
#: generous headroom while preventing a compromised worker from exhausting server memory.
DEFAULT_MAX_STDOUT_BYTES = 16 * 1024 * 1024

#: Maximum bytes the parent will drain from the worker's stderr before killing it.
#: stderr is never propagated to callers, so any flood is strictly hostile or broken.
DEFAULT_MAX_STDERR_BYTES = 64 * 1024

_MEMORY_LIMIT_ENV = "MENHIR_EXTRACT_MEMORY_LIMIT_BYTES"
_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class WorkerOutcome:
    root: Path
    file_count: int
    total_bytes: int
    digests: dict[str, str]


def _apply_memory_limit(memory_limit_bytes: int) -> None:  # pragma: no cover -- POSIX only
    """Apply the address-space ceiling inside the child, without using preexec_fn."""
    if sys.platform == "win32" or memory_limit_bytes <= 0:
        return
    try:
        import resource
    except ImportError:
        return

    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    effective = memory_limit_bytes
    if hard != resource.RLIM_INFINITY:
        effective = min(effective, hard)
    resource.setrlimit(resource.RLIMIT_AS, (effective, effective))


def _apply_memory_limit_from_env() -> None:  # pragma: no cover -- POSIX only
    """Read the memory ceiling passed by the parent and apply it before reading any input."""
    raw = os.environ.get(_MEMORY_LIMIT_ENV)
    if not raw:
        return
    try:
        limit = int(raw)
    except ValueError:
        return
    _apply_memory_limit(limit)


def _run_bounded_subprocess(
    argv: list[str],
    *,
    stdin_bytes: bytes,
    timeout_s: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    env: dict[str, str],
) -> tuple[int, bytes, bool]:
    """Run `argv` with bounded stdout/stderr consumption and a wall-clock timeout.

    Returns `(returncode, stdout_bytes, output_exceeded)`. Raises `subprocess.TimeoutExpired`
    if the deadline elapses before the child exits or overflows its output cap.
    """
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    overflow = threading.Event()
    stdout_chunks: list[bytes] = []

    def _kill_for_overflow() -> None:
        overflow.set()
        try:
            proc.kill()
        except OSError:
            pass

    def _write_stdin() -> None:
        try:
            proc.stdin.write(stdin_bytes)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _read_stdout() -> None:
        total = 0
        try:
            while True:
                # read1 returns available bytes without waiting to fill the requested block.
                size = min(_READ_CHUNK_BYTES, max(1, max_stdout_bytes - total + 1))
                chunk = proc.stdout.read1(size)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_stdout_bytes:
                    _kill_for_overflow()
                    break
                stdout_chunks.append(chunk)
        except OSError:
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    def _drain_stderr() -> None:
        total = 0
        try:
            while True:
                size = min(_READ_CHUNK_BYTES, max(1, max_stderr_bytes - total + 1))
                chunk = proc.stderr.read1(size)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_stderr_bytes:
                    _kill_for_overflow()
                    break
        except OSError:
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    threads = (
        threading.Thread(target=_write_stdin, daemon=True),
        threading.Thread(target=_read_stdout, daemon=True),
        threading.Thread(target=_drain_stderr, daemon=True),
    )
    for thread in threads:
        thread.start()

    try:
        returncode = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
        for thread in threads:
            thread.join(timeout=1.0)
        if overflow.is_set():
            return proc.returncode or -1, b"", True
        raise

    deadline = time.monotonic() + 2.0
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)

    if overflow.is_set():
        return returncode, b"", True
    return returncode, b"".join(stdout_chunks), False


def run_extraction(
    archive_path: Path,
    root: Path,
    *,
    lease: ExtractionLease,
    lease_root: Path,
    lease_ttl_s: float,
    limits: SnapshotLimits = PROVISIONAL_LIMITS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    memory_limit_bytes: int = DEFAULT_MEMORY_LIMIT_BYTES,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    child_argv: list[str] | None = None,
    allowed_secret_paths: frozenset[str] = frozenset(),
) -> WorkerOutcome:
    """Extract `archive_path` into `root` in a child process.

    `child_argv` is injected rather than hooked: a production module with a test-only branch in it
    is a production module that can take that branch in production. Tests substitute a child that
    hangs or dies; nothing in this file knows it is being tested.
    """
    if root.exists():
        raise ExtractionError(ERR_ROOT_EXISTS, "the extraction root already exists")

    job = json.dumps(
        {
            "archive_path": str(archive_path),
            "root": str(root),
            "lease": {
                "project_key": lease.project_key,
                "upload_id": lease.upload_id,
                "owner": lease.owner,
                "generation": lease.generation,
                "expires_at": lease.expires_at,
            },
            "lease_root": str(lease_root),
            "lease_ttl_s": lease_ttl_s,
            "max_file_count": limits.max_file_count,
            "max_file_bytes": limits.max_file_bytes,
            "max_total_bytes": limits.max_total_bytes,
            # The parsed manifest's `allowed_secret_paths` (#814); empty refuses every match.
            "allowed_secret_paths": sorted(allowed_secret_paths),
        }
    )
    argv = child_argv or [sys.executable, "-m", "menhir.snapshot.extract_worker"]

    child_env = os.environ.copy()
    child_env[_MEMORY_LIMIT_ENV] = str(memory_limit_bytes)

    try:
        returncode, stdout_bytes, output_exceeded = _run_bounded_subprocess(
            argv,
            stdin_bytes=job.encode("utf-8"),
            timeout_s=timeout_s,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
            env=child_env,
        )
    except subprocess.TimeoutExpired as exc:
        # The child was killed. It ran no `except`, so its own cleanup never happened and the
        # half-written root is still there -- the parent owns removing it. This is the case the
        # in-process cleanup cannot cover, and the reason it is not enough on its own.
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_TIMEOUT, f"extraction exceeded its {timeout_s:.0f}s deadline"
        ) from exc

    if output_exceeded:
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_OUTPUT_TOO_LARGE,
            "the extraction worker exceeded its output limit",
        )

    if returncode != 0:
        # Includes a segfault and an OOM kill, neither of which produces a usable reply. stderr is
        # deliberately NOT propagated: the child was parsing attacker-chosen bytes.
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_CRASHED,
            f"the extraction worker exited with status {returncode}",
        )

    try:
        reply = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_UNREADABLE,
            "the extraction worker did not return a readable result",
        ) from exc

    if not isinstance(reply, dict):
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_UNREADABLE,
            "the extraction worker did not return a readable result",
        )

    if not reply.get("ok"):
        # A refusal the child reached in an orderly way: it cleaned its own root, so the parent
        # does not. Its code travels; its message does not.
        raise ExtractionError(
            str(reply.get("code") or ERR_WORKER_CRASHED), "the extraction was refused"
        )

    try:
        return WorkerOutcome(
            root=Path(reply["root"]),
            file_count=int(reply["file_count"]),
            total_bytes=int(reply["total_bytes"]),
            digests=dict(reply.get("digests") or {}),
        )
    except (KeyError, TypeError, ValueError) as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise ExtractionError(
            ERR_WORKER_UNREADABLE,
            "the extraction worker did not return a readable result",
        ) from exc


def _main() -> int:
    """Child entrypoint: apply memory limit, read one job from stdin, write one JSON result."""
    _apply_memory_limit_from_env()
    try:
        job = json.loads(sys.stdin.read())
        archive_path = Path(job["archive_path"])
        limits = SnapshotLimits(
            max_file_count=int(job["max_file_count"]),
            max_file_bytes=int(job["max_file_bytes"]),
            max_total_bytes=int(job["max_total_bytes"]),
        )
        leases = LeaseStore(Path(job["lease_root"]), ttl_s=float(job["lease_ttl_s"]))
        raw_lease = job["lease"]
        lease = ExtractionLease(
            project_key=raw_lease["project_key"],
            upload_id=raw_lease["upload_id"],
            owner=raw_lease["owner"],
            generation=int(raw_lease["generation"]),
            expires_at=float(raw_lease["expires_at"]),
        )

        plan: list[PlannedEntry] = plan_archive(archive_path, limits)
        result = materialize(
            archive_path,
            plan,
            Path(job["root"]),
            lease=lease,
            leases=leases,
            limits=limits,
            allowed_secret_paths=frozenset(
                str(item) for item in job.get("allowed_secret_paths") or ()
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- every failure becomes a code, never a traceback
        code = getattr(exc, "code", None)
        sys.stdout.write(json.dumps({"ok": False, "code": code or ERR_WORKER_CRASHED}))
        return 0

    sys.stdout.write(
        json.dumps(
            {
                "ok": True,
                "root": str(result.root),
                "file_count": result.file_count,
                "total_bytes": result.total_bytes,
                "digests": result.digests,
            }
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover -- exercised as a subprocess
    sys.exit(_main())
