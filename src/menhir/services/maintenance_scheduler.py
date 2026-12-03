"""Periodic maintenance scheduler for deferred enrichment operations."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Awaitable, Callable
from uuid import uuid4

from menhir.domain.projection_lifecycle import (
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionWorkError,
)
from menhir.infrastructure.circuit_breaker import provider_unavailable_reason
from menhir.infrastructure.graph_backend import SagaOwnershipRevoked, revocation_scope
from menhir.infrastructure.telemetry import record_failure_event, record_mcp_event
from menhir.services.projection_reconciliation import ProjectionReconciler
from menhir.services.scheduler_lease import (
    SchedulerLeaseStore,
    _utc_now_iso,
    clear_local_scheduler,
    register_local_scheduler,
)
from menhir.services.scheduler_protocols import (
    JOB_FAILED_KEY,
    SchedulerGraphAdapter,
    SchedulerIngestService,
    SchedulerLeaseStoreProtocol,
    SchedulerLifecycleService,
)
from menhir.services.scheduler_tasks import (
    derived_rederive,
    erasure_fence_orphans,
    erasure_twin_compensation,
    prune_telemetry_tables,
    auto_resolve_conflicts,
    compute_failed_retry_delay_s,
    confirm_conflicts,
    observe_queue_health,
    recover_stale_leases,
    sidecar_compaction,
    refresh_structure_graphs,
    review_unresolved_conflicts,
    prune_telemetry_revisions,
    retry_failed_enrichments,
    consolidate_personal_memory,
    sync_experience_counters,
    sync_verifiers_job,
)
from menhir.services.source_embedding_repair import repair_source_embeddings

if TYPE_CHECKING:
    from menhir.services.projection_upgrade import RetainedWorkResolver

logger = logging.getLogger(__name__)

_PROJECTION_BATCH_SIZE = 100
_PROJECTION_INTERVAL_S = 30.0
# The retained-work pass (#1145) runs in slices of this many seconds, every few seconds,
# so the lane's reconcile job still runs between slices.
_RETAINED_SLICE_S = 10.0
_RETAINED_INTERVAL_S = 5.0


class _LeaseLostDuringJob(Exception):
    """Raised when a job is abandoned because lease ownership stopped being provable.

    Distinct from a job failure: nothing went wrong with the work, this process simply lost
    the right to be doing it (CF-100).
    """

    def __init__(self, operation: str) -> None:
        super().__init__(
            f"maintenance job `{operation}` abandoned: scheduler lease ownership is no longer provable"
        )
        self.operation = operation


@dataclass
class _JobState:
    interval_s: float
    last_started_at: str | None = None
    last_completed_at: str | None = None
    last_duration_ms: int | None = None
    last_success: bool | None = None
    last_result: dict[str, object] | None = None
    runs: int = 0
    # A one-shot job that has finished: never due again; its last result stays in status.
    retired: bool = False


@dataclass
class MaintenanceScheduler:
    """Run periodic maintenance jobs inside the MCP server process."""

    ingest_service: SchedulerIngestService
    graph_adapter: SchedulerGraphAdapter
    lifecycle_service: SchedulerLifecycleService | None = None
    stale_recovery_interval_s: float = 30.0
    queue_health_interval_s: float = 30.0
    failed_retry_interval_s: float = 30.0
    conflict_auto_resolve_interval_s: float = 86400.0
    conflict_auto_resolve_max_age_days: int = 14
    conflict_auto_resolve_limit: int = 50
    conflict_confirm_interval_s: float = 3600.0
    conflict_confirm_limit: int = 20
    conflict_review_unresolved_interval_s: float = 604800.0  # weekly
    conflict_review_unresolved_limit: int = 50
    structure_watcher_interval_s: float = 1800.0
    structure_watcher_enabled: bool = True
    experience_counter_interval_s: float = 3600.0
    experience_counter_enabled: bool = True
    experience_embed: Callable[[str], "list[float] | None"] | None = None
    experience_embed_version: str | None = None   # 4a.1: model id stamped on write-time observation embeddings
    # Retry for source-memory embeds the ingest step gave up on (services/source_embedding_repair.py).
    # Registered only when enabled AND both callables are wired (core/runtime.py). On by default
    # since #168 freeze; kept as a test seam.
    source_embedding_repair_enabled: bool = True
    source_embedding_repair_interval_s: float = 300.0
    source_embedding_repair_budget: int = 200
    source_embedding_embed: Callable[[str], Awaitable["list[float] | None"]] | None = None
    source_embedding_model_name: Callable[[], str] | None = None
    verifier_sync_interval_s: float = 300.0
    verifier_sync_enabled: bool = False
    verifier_repo: object | None = None
    verifier_context: object | None = None
    personal_memory_interval_s: float = 300.0
    personal_memory_llm: Callable[[str, str], str] | None = None
    personal_memory_k: int = 3
    counting_enabled: bool = False
    counting_perceiver_version: str = "v1"
    counting_extract_v2: bool = True
    counting_match: bool = True
    counting_lease_seconds: int = 900
    personal_memory_call_budget: int | None = None
    # ScalarStateView typed-scalar shadow path (Piece C.4.3), gated inside the same consolidation job.
    # When on, the job runs typed-scalar extract -> gate -> bind -> persist -> rebuild over its own
    # scalar watermark cursor.
    scalar_state_enabled: bool = False
    scalar_state_perceiver_version: str = "v1"
    # Drop the free-text attribute name from the k-sample vote and reconcile it modally afterwards.
    # ON by default (lenient-agreement defaults, 2026-09, matching MemorySettings);
    # RECALL-affecting when on (more claims clear the gate), not behavior-neutral.
    scalar_reconcile_attribute: bool = True
    # The same identity-smearing defect relocated into scope/subject, plus first-person folding.
    # Scope/subject ON by default (matching MemorySettings).
    # All RECALL-affecting when on, exactly as the attribute switch above.
    scalar_reconcile_scope: bool = True
    scalar_reconcile_subject: bool = True
    # Typed-scalar agreement only. Default 2/3 matches MemorySettings (two of three votes at k=3).
    scalar_threshold: float = 2 / 3
    # Build advisory scalar_history Views alongside scalar_state at ingest and repair time.
    scalar_history_enabled: bool = False
    # #519: keep a hedged single number as an `approximate` claim (default off).
    scalar_approximate_enabled: bool = False
    # ADR 0011 consolidation evaluation receipt (default off).
    scalar_evaluation_receipts_enabled: bool = False
    lifecycle_consolidation_interval_s: float = 86400.0  # daily
    lifecycle_consolidation_enabled: bool = True
    lifecycle_decay_interval_s: float = 86400.0  # daily
    lifecycle_decay_enabled: bool = True
    # Retention for the telemetry sidecar's memory_revisions table. The pruner and the
    # MENHIR_REVISION_RETENTION_DAYS setting both existed; nothing connected them, so the
    # documented window was never enforced. 0 disables the job entirely.
    revision_retention_days: int = 14
    # CF-171: sidecar retention, tiered by role. See scheduler_tasks.prune_telemetry_tables.
    telemetry_observability_retention_days: int = 30
    telemetry_diagnostic_retention_days: int = 90
    revision_prune_interval_s: float = 86400.0  # daily
    # Erasure rebuild P3: VACUUM + wal_checkpoint(TRUNCATE) of the sidecar, which is what turns an
    # `erased_pending_physical` op into one whose sidecar bytes are gone. <= 0 disables the job.
    sidecar_compaction_interval_s: float = 3600.0  # hourly
    recovery_limit: int = 100
    failed_retry_limit: int = 50
    tick_interval_s: float = 1.0
    lease_name: str = "maintenance_scheduler"
    lease_duration_s: float = 90.0
    lease_heartbeat_s: float = 30.0
    lease_store: SchedulerLeaseStoreProtocol = field(default_factory=SchedulerLeaseStore)
    projection_workers: tuple[ProjectionReconciler, ...] = field(default=(), repr=False)
    # One per published definition above version 1; its lane runs the retained-work pass.
    projection_retained: tuple[RetainedWorkResolver, ...] = field(default=(), repr=False)
    _task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _stop_event: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    # Set ONLY by _mark_lease_lost. Deliberately separate from _stop_event: an orderly stop
    # lets the running job finish, a lost lease must interrupt it (CF-100).
    _lease_lost_event: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _state_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _jobs: dict[str, _JobState] = field(default_factory=dict, init=False, repr=False)
    _projection_jobs: dict[str, ProjectionReconciler] = field(default_factory=dict, init=False, repr=False)
    _retained_jobs: dict[str, RetainedWorkResolver] = field(default_factory=dict, init=False, repr=False)
    _projection_lanes: tuple[_ProjectionLane, ...] = field(default=(), init=False, repr=False)
    _owner_id: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}:{uuid4()}", init=False, repr=False)
    _owner_pid: int = field(default_factory=os.getpid, init=False, repr=False)
    _lease_acquired: bool = field(default=False, init=False, repr=False)
    _lease_lost: bool = field(default=False, init=False, repr=False)
    # Monotonic deadline past which this process can no longer PROVE it holds the lease.
    # 0.0 means "never established". See _lease_is_provable (CF-100).
    _lease_valid_until: float = field(default=0.0, init=False, repr=False)
    _lease_blocked_reason: str | None = field(default=None, init=False, repr=False)
    _last_force_takeover_at: str | None = field(default=None, init=False, repr=False)
    _last_force_takeover_reason: str | None = field(default=None, init=False, repr=False)
    _last_force_takeover_from: dict[str, object] | None = field(default=None, init=False, repr=False)
    # Monotonic deadline before which THIS owner must not run jobs, because a displaced owner's
    # own provable window has not expired yet (CF-241). 0.0 means "no displaced owner to outlive".
    _jobs_blocked_until: float = field(default=0.0, init=False, repr=False)
    # Standby (#170): a start() that could not take the lease retries on the heartbeat cadence until
    # it does or stop() runs. The lease row still decides every acquire, so a live owner keeps it.
    _standby_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    # True from start() until stop(); the standby re-checks it under _state_lock before acquiring.
    _want_running: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._jobs = {
            "recover_stale_leases": _JobState(interval_s=self.stale_recovery_interval_s),
            "retry_failed_enrichments": _JobState(interval_s=self.failed_retry_interval_s),
            "observe_queue_health": _JobState(interval_s=self.queue_health_interval_s),
            "auto_resolve_conflicts": _JobState(interval_s=self.conflict_auto_resolve_interval_s),
            "confirm_conflicts": _JobState(interval_s=self.conflict_confirm_interval_s),
            "review_unresolved_conflicts": _JobState(interval_s=self.conflict_review_unresolved_interval_s),
        }
        if self.structure_watcher_enabled:
            self._jobs["refresh_structure_graphs"] = _JobState(interval_s=self.structure_watcher_interval_s)
        if self.experience_counter_enabled:
            self._jobs["sync_experience_counters"] = _JobState(interval_s=self.experience_counter_interval_s)
        if self.verifier_sync_enabled and self.verifier_repo is not None:
            self._jobs["sync_verifiers"] = _JobState(interval_s=self.verifier_sync_interval_s)
        if (
            self.source_embedding_repair_enabled
            and self.source_embedding_embed is not None
            and self.source_embedding_model_name is not None
        ):
            self._jobs["repair_source_embeddings"] = _JobState(
                interval_s=self.source_embedding_repair_interval_s
            )
        if (
            (self.scalar_state_enabled or self.counting_enabled)
            and self.personal_memory_llm is not None
        ):
            self._jobs["consolidate_personal_memory"] = _JobState(interval_s=self.personal_memory_interval_s)
        if self.lifecycle_service is not None and self.lifecycle_consolidation_enabled:
            self._jobs["consolidate_lifecycle"] = _JobState(interval_s=self.lifecycle_consolidation_interval_s)
        if self.lifecycle_service is not None and self.lifecycle_decay_enabled:
            self._jobs["decay_lifecycle"] = _JobState(interval_s=self.lifecycle_decay_interval_s)
        if self.revision_retention_days > 0:
            self._jobs["prune_telemetry_revisions"] = _JobState(
                interval_s=self.revision_prune_interval_s
            )
        # CF-171: registered when EITHER tier is enabled, since the two windows are independent
        # and an operator may disable one without disabling the other.
        if (
            self.telemetry_observability_retention_days > 0
            or self.telemetry_diagnostic_retention_days > 0
        ):
            self._jobs["prune_telemetry_tables"] = _JobState(
                interval_s=self.revision_prune_interval_s
            )
        # Erasure completeness: erase Graphiti twins orphaned by an erase racing enrichment.
        self._jobs["erasure_twin_compensation"] = _JobState(interval_s=600.0)
        # CF-324: an erase whose fence release failed leaves its op in erasing_ops.
        self._jobs["erasure_fence_orphans"] = _JobState(interval_s=300.0)
        # Rewrite or drop facts/entities an erasure flagged rederive_pending.
        self._jobs["derived_rederive"] = _JobState(interval_s=900.0)
        if self.sidecar_compaction_interval_s > 0:
            self._jobs["sidecar_compaction"] = _JobState(interval_s=self.sidecar_compaction_interval_s)
        if len({worker.definition_id for worker in self.projection_workers}) != len(self.projection_workers):
            raise ValueError("duplicate projection worker for a definition")
        retained = {resolver.definition_id: resolver for resolver in self.projection_retained}
        if len(retained) != len(self.projection_retained) or not set(retained) <= {
            worker.definition_id for worker in self.projection_workers
        }:
            raise ValueError("a retained-work resolver needs exactly one projection worker")
        self._projection_lanes = tuple(
            _ProjectionLane(
                worker=worker,
                ingest_service=self.ingest_service,
                graph_adapter=self.graph_adapter,
                lease_name=f"{self.lease_name}:projection:{worker.definition_id}:v{worker.definition_version}",
                lease_store=self.lease_store,
                lease_duration_s=self.lease_duration_s,
                lease_heartbeat_s=self.lease_heartbeat_s,
                tick_interval_s=self.tick_interval_s,
                retained=retained.get(worker.definition_id),
            )
            for worker in self.projection_workers
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def is_running(self) -> bool:
        """Whether the loop for this scheduler's own lease is running."""
        return self._task is not None and not self._task.done()

    def _has_running_jobs(self) -> bool:
        return self.is_running() or any(lane.is_running() for lane in self._projection_lanes)

    async def start(
        self,
        *,
        force_takeover: bool = False,
        takeover_reason: str | None = None,
    ) -> bool:
        async with self._state_lock:
            self._want_running = True
            started = self._start_locked(
                force_takeover=force_takeover, takeover_reason=takeover_reason)
            if started:
                self._cancel_standby()
            elif not self._lease_lost and (
                self._standby_task is None or self._standby_task.done()
            ):
                # Not after a lost lease: one job thread from that ownership may still be running
                # (see _await_job_under_lease), so re-acquiring then stays an operator action.
                self._standby_task = asyncio.create_task(
                    self._standby_loop(), name="menhir-maintenance-standby")
            for lane in self._projection_lanes:
                await lane.start()
            return started or (not force_takeover and self._has_running_jobs())

    async def _standby_loop(self) -> None:
        """Retry the lease until this process owns it, or stop() withdraws the request."""
        me = asyncio.current_task()
        interval = self._heartbeat_interval_s()
        while True:
            await asyncio.sleep(interval)
            async with self._state_lock:
                if self._standby_task is not me or not self._want_running:
                    return
                try:
                    started = self._start_locked(
                        force_takeover=False, takeover_reason=None, quiet=True)
                except Exception:
                    # A store error says nothing about who owns the lease; keep standing by.
                    logger.warning("Maintenance scheduler standby acquire errored owner_id=%s",
                                   self._owner_id, exc_info=True)
                    continue
                if started:
                    self._standby_task = None
                    logger.info("Maintenance scheduler acquired the lease from standby owner_id=%s",
                                self._owner_id)
                    return

    def _cancel_standby(self) -> asyncio.Task[None] | None:
        """Withdraw the standby; the caller holds _state_lock. Returns the cancelled task."""
        standby, self._standby_task = self._standby_task, None
        if standby is not None and not standby.done():
            standby.cancel()
            return standby
        return None

    def _start_locked(
        self,
        *,
        force_takeover: bool,
        takeover_reason: str | None,
        quiet: bool = False,
    ) -> bool:
        """The acquire-and-launch step. The caller holds _state_lock."""
        if self.is_running():
            return True
        acquire_started = time.monotonic()
        if force_takeover:
            previous_owner = self.lease_store.force_acquire(
                lease_name=self.lease_name,
                owner_id=self._owner_id,
                owner_pid=self._owner_pid,
                lease_duration_s=self.lease_duration_s,
            )
            acquired = True
            self._last_force_takeover_at = _utc_now_iso()
            self._last_force_takeover_reason = (takeover_reason or "manual").strip() or "manual"
            self._last_force_takeover_from = previous_owner
            self._block_jobs_until_displaced_owner_expires(previous_owner, acquire_started)
            logger.warning(
                "Maintenance scheduler lease force takeover; lease=%s previous_owner_pid=%s "
                "reason=%s jobs_deferred_s=%.1f",
                self.lease_name,
                previous_owner.get("owner_pid") if previous_owner is not None else None,
                self._last_force_takeover_reason,
                max(0.0, self._jobs_blocked_until - time.monotonic()),
            )
        else:
            acquired = self.lease_store.try_acquire(
                lease_name=self.lease_name,
                owner_id=self._owner_id,
                owner_pid=self._owner_pid,
                lease_duration_s=self.lease_duration_s,
            )
        self._lease_acquired = acquired
        if not acquired:
            lease = self.lease_store.fetch(lease_name=self.lease_name)
            self._lease_blocked_reason = (
                f"lease_held_by_pid={lease.get('owner_pid')}" if lease is not None else "lease_unavailable"
            )
            # A standby retry logs quietly: a live owner may hold the lease for hours.
            (logger.debug if quiet else logger.warning)(
                "Maintenance scheduler start skipped; lease=%s owner_pid=%s owner_id=%s",
                self.lease_name,
                lease.get("owner_pid") if lease is not None else None,
                lease.get("owner_id") if lease is not None else None,
            )
            return False
        self._lease_blocked_reason = None
        # The acquire is itself a proof of ownership; without stamping it here the first
        # job of the run would be refused for want of a renewal that has not happened yet.
        self._stamp_lease_deadline(acquire_started)
        register_local_scheduler(self.lease_name, self._owner_id, self._lease_is_provable)
        self._lease_lost_event.clear()
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._run_loop(),
            name="menhir-maintenance-scheduler",
        )
        return True

    async def force_takeover(self, reason: str = "manual") -> bool:
        """Force this process to take the scheduler lease for troubleshooting."""
        return await self.start(force_takeover=True, takeover_reason=reason)

    async def stop(self) -> bool:
        """Stop the loops and release their leases. Return whether any were running.

        THE WHOLE SEQUENCE HOLDS `_state_lock` (CF-240). It used to drop the lock right after
        clearing `_task`, then await the task and release the lease outside it. A `start()`
        arriving in that window saw `is_running()` False, re-acquired -- `try_acquire` admits
        `existing_owner_id == owner_id`, and this is the same instance, so the guard was no
        guard -- cleared `_stop_event`, and created a second `_run_loop`. Then this method
        resumed and released the lease the NEW loop believed it held: a live loop running
        maintenance with no lease row, and any other process free to acquire and run
        concurrently.

        `owner_id` cannot distinguish those two acquires, because it is per-instance and stable
        across start/stop cycles. Serializing the sequence is what makes the interleaving
        impossible; detecting it afterwards would be too late, the release having already
        happened.

        Safe to hold across the await: nothing reachable from `_run_loop` takes `_state_lock`,
        and the loop is bounded -- it checks `_stop_event` once per tick and once per job -- so
        this cannot deadlock or hang longer than the previous code's own unguarded `await task`.
        """
        async with self._state_lock:
            was_running = self._has_running_jobs()
            # Withdraw the standby first, so it cannot acquire after this stop. It cannot be inside
            # _start_locked now (we hold the lock), so awaiting the cancel cannot deadlock.
            self._want_running = False
            standby = self._cancel_standby()
            if standby is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await standby
            task = self._task
            # Withdraw the registration first: enrichment must stop claiming as soon as the stop
            # begins, not after the loop has drained.
            clear_local_scheduler(self.lease_name, self._owner_id)
            if task is not None:
                self._stop_event.set()
            if self._projection_lanes:
                await asyncio.gather(*(lane.stop() for lane in self._projection_lanes))
            if task is None:
                if self._lease_acquired:
                    self.lease_store.release(lease_name=self.lease_name, owner_id=self._owner_id)
                    self._lease_acquired = False
                return was_running
            self._task = None
            if task.cancelled():
                logger.debug(
                    "Maintenance scheduler task already cancelled during stop owner_id=%s",
                    self._owner_id,
                )
            else:
                await task
            if self._lease_acquired:
                self.lease_store.release(lease_name=self.lease_name, owner_id=self._owner_id)
                self._lease_acquired = False
            return was_running

    def status_snapshot(self) -> dict[str, object]:
        lease = self.lease_store.fetch(lease_name=self.lease_name)
        jobs = dict(self._jobs)
        for lane in self._projection_lanes:
            jobs.update(lane._jobs)
        return {
            "running": self._has_running_jobs(),
            "lease": {
                "name": self.lease_name,
                "owner_id": self._owner_id,
                "owner_pid": self._owner_pid,
                "acquired": self._lease_acquired,
                "blocked_reason": self._lease_blocked_reason,
                "standby": self._standby_task is not None and not self._standby_task.done(),
                "active_owner": lease,
                "last_forced_takeover": {
                    "at": self._last_force_takeover_at,
                    "reason": self._last_force_takeover_reason,
                    "previous_owner": self._last_force_takeover_from,
                },
            },
            "jobs": {
                name: {
                    "interval_s": job.interval_s,
                    "last_started_at": job.last_started_at,
                    "last_completed_at": job.last_completed_at,
                    "last_duration_ms": job.last_duration_ms,
                    "last_success": job.last_success,
                    "last_result": job.last_result,
                    "runs": job.runs,
                }
                for name, job in jobs.items()
            },
            **({
                "maintenance_running": self.is_running(),
                "projection_leases": {
                    name: lane.status_snapshot()["lease"]
                    for lane in self._projection_lanes for name in lane._jobs
                },
            } if self._projection_lanes else {}),
        }

    # ------------------------------------------------------------------
    # Run loop
    # ------------------------------------------------------------------

    def _heartbeat_interval_s(self) -> float:
        """Lease heartbeat cadence.

        Frequent enough that an in-flight job can never let the lease silently expire under a
        second owner (bug AR-02). Capped at a third of the lease window so at least two
        heartbeats fit inside every lease, and floored so tests with tiny leases still tick.
        """
        return max(0.05, min(self.lease_heartbeat_s, self.lease_duration_s / 3.0))

    def _block_jobs_until_displaced_owner_expires(
        self, previous_owner: dict[str, object] | None, acquire_started: float
    ) -> None:
        """Defer THIS owner's jobs until the displaced owner can no longer believe it owns the
        lease (CF-241).

        `force_acquire` overwrites the row unconditionally -- that is what an operator escape hatch
        is for, and it stays. What it cannot do is tell the displaced process anything. That process
        gates its own mutations on `_lease_is_provable()`, a MONOTONIC deadline stamped at its last
        successful renewal, so it keeps running jobs until its next heartbeat renewal fails. Between
        the takeover and that heartbeat, two loops run maintenance against the same graph -- which
        is the one thing the lease exists to prevent.

        The durable fact that bounds the displaced owner is the row we just replaced:
        `lease_expires_at` is the latest moment it could still consider itself provable, because its
        own deadline was stamped from a renewal no later than that. Waiting past it is therefore a
        PROOF, not an estimate. Detecting the displacement faster from the other side would be an
        improvement, not a substitute: nothing the taking process does can make a stalled or
        suspended peer notice sooner.

        The lease is still claimed immediately, so no third process can take it while we wait, and
        the loop still starts -- only job EXECUTION is deferred. Takeover of an already-expired,
        absent, or self-owned lease waits for nothing.
        """
        self._jobs_blocked_until = 0.0
        if not previous_owner:
            return
        if str(previous_owner.get("owner_id") or "") == self._owner_id:
            return
        try:
            expires_at = float(previous_owner.get("lease_expires_at"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            # An unreadable expiry is not evidence the peer is finished. Fall back to a full lease
            # duration, which is the longest any owner's provable window can be.
            self._jobs_blocked_until = acquire_started + self.lease_duration_s
            return
        # The row's clock is wall-clock (`time.time`); the gate is monotonic. Convert through the
        # REMAINING interval rather than comparing the two clocks, which are not commensurable.
        remaining = expires_at - time.time()
        if remaining <= 0.0:
            return
        self._jobs_blocked_until = acquire_started + min(remaining, self.lease_duration_s)

    def _jobs_are_deferred(self) -> bool:
        """True while a displaced owner could still be mutating (CF-241)."""
        return time.monotonic() < self._jobs_blocked_until

    def _stamp_lease_deadline(self, acquired_at: float) -> None:
        """Record how long this process can prove it owns the lease.

        `acquired_at` is sampled BEFORE the store call, never after: the store's own expiry
        starts running during that call, so dating the window from the return value would
        claim validity the store does not grant. Erring short can only stop work early.
        """
        self._lease_valid_until = acquired_at + self.lease_duration_s

    def _renew_lease(self) -> bool:
        """Renew the lease and, on success, extend the provable-ownership deadline.

        Every renewal in this class goes through here, so no path can refresh the lease
        without refreshing the deadline that authorizes mutation.
        """
        started = time.monotonic()
        renewed = self.lease_store.renew(
            lease_name=self.lease_name,
            owner_id=self._owner_id,
            owner_pid=self._owner_pid,
            lease_duration_s=self.lease_duration_s,
        )
        if renewed:
            self._stamp_lease_deadline(started)
        return renewed

    def _lease_is_provable(self) -> bool:
        """True only while a successful renewal still covers the present moment (CF-100).

        This is deliberately not "has something told me I lost the lease". A renewal that
        returns False is one way to lose it; the others leave no signal at all:

        - the event loop is blocked long enough that the heartbeat never runs (CF-99), so no
          renewal is attempted and none can fail;
        - the heartbeat task dies on an unexpected store error;
        - the process is suspended.

        In each case the lease expires under a live holder and another scheduler acquires it,
        while every in-memory flag here still says "owner". Only the clock catches that.
        """
        if self._lease_lost:
            return False
        return time.monotonic() < self._lease_valid_until

    def _mark_lease_lost(self) -> None:
        self._lease_lost = True
        self._lease_acquired = False
        self._lease_valid_until = 0.0
        self._lease_blocked_reason = "lease_lost"
        clear_local_scheduler(self.lease_name, self._owner_id)
        self._lease_lost_event.set()
        # Wake the job loop so it stops before starting more work. A forced takeover
        # (bug FC-02) must not let the displaced owner keep mutating shared state.
        self._stop_event.set()

    async def _heartbeat_loop(self) -> None:
        """Renew the lease on a fixed cadence independent of job execution.

        Without this, the lease was renewed only once per loop iteration and then a batch of
        unbounded awaited jobs ran; a job longer than the lease let another process acquire
        the "expired" lease and mutate shared state concurrently (AR-02). On renewal failure —
        lease lost, or force-taken-over by another owner — signal the loop to stop (FC-02).
        """
        interval = self._heartbeat_interval_s()
        while not self._stop_event.is_set() and not self._lease_lost:
            try:
                renewed = self._renew_lease()
            except Exception:
                # A store error is not evidence that the lease was taken: it is evidence that
                # ownership is unknown. Declaring loss here would let one locked SQLite write
                # stop maintenance outright. Keep ticking and let the deadline decide -- if the
                # errors persist past _lease_valid_until, _lease_is_provable goes false on its
                # own and every job is refused. What must not happen is this task dying and
                # leaving the job loop running with nothing renewing anything (CF-100).
                logger.warning(
                    "Maintenance scheduler lease renewal errored; ownership unproven until it "
                    "succeeds owner_id=%s",
                    self._owner_id,
                    exc_info=True,
                )
                renewed = True
            if not renewed:
                logger.warning(
                    "Maintenance scheduler lease lost during heartbeat; stopping owner_id=%s",
                    self._owner_id,
                )
                self._mark_lease_lost()
                return
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _run_loop(self) -> None:
        logger.info("Maintenance scheduler started")
        self._lease_lost = False
        self._lease_lost_event.clear()
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name="menhir-maintenance-heartbeat"
        )
        try:
            while not self._stop_event.is_set():
                try:
                    renewed: bool | None = (not self._lease_lost) and self._renew_lease()
                except Exception:
                    # CF-328: a store error is "not renewed this tick", not a lost lease (same
                    # rule as _heartbeat_loop). Letting it escape killed this task for good, and
                    # with it the provable lease the strict enrichment gate depends on.
                    logger.warning(
                        "Maintenance scheduler lease renewal errored in the job loop; "
                        "ownership unproven until it succeeds owner_id=%s",
                        self._owner_id,
                        exc_info=True,
                    )
                    renewed = None
                if renewed is False:
                    self._mark_lease_lost()
                    logger.warning("Maintenance scheduler lease lost; stopping loop owner_id=%s", self._owner_id)
                    break
                if renewed:
                    # Jobs self-gate on _lease_is_provable; an errored tick runs none.
                    await self._run_due_jobs()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_interval_s)
                except asyncio.TimeoutError:
                    continue
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
            logger.info("Maintenance scheduler stopped")

    async def _run_due_jobs(self) -> None:
        now = datetime.now(timezone.utc)
        for name, job in self._jobs.items():
            if self._stop_event.is_set() or (
                self._lease_supervision_active() and not self._lease_is_provable()
            ):
                # Lease unprovable or shutdown requested mid-batch: stop before the next job so
                # a displaced owner does not keep running maintenance (FC-02 / AR-02 / CF-100).
                # `_lease_is_provable` rather than `_lease_lost`, because the dangerous case is
                # the one where nothing set that flag: the deadline passed unnoticed.
                return
            if self._jobs_are_deferred():
                # We force-took this lease and the owner we displaced could still believe it holds
                # it (CF-241). Its provable window is bounded by the row we replaced; until that
                # passes, running a job here would put two loops on the same graph.
                logger.warning(
                    "Maintenance jobs deferred for %.1fs after a forced takeover; the displaced "
                    "owner's lease has not expired yet",
                    self._jobs_blocked_until - time.monotonic(),
                )
                return
            if job.retired:
                continue
            if job.last_started_at is not None:
                last_started = datetime.fromisoformat(job.last_started_at)
                if (now - last_started).total_seconds() < job.interval_s:
                    continue
            if name == "recover_stale_leases":
                await self._run_job(job, "scheduler_recover_stale_leases", self._make_recover_stale_leases())
            elif name == "retry_failed_enrichments":
                await self._run_job(job, "scheduler_retry_failed_enrichments", self._make_retry_failed_enrichments())
            elif name == "observe_queue_health":
                await self._run_job(job, "scheduler_queue_health", self._make_observe_queue_health())
            elif name == "auto_resolve_conflicts":
                if self.lifecycle_service is not None:
                    await self._run_job(job, "scheduler_auto_resolve_conflicts", self._make_auto_resolve_conflicts())
            elif name == "confirm_conflicts":
                if self.lifecycle_service is not None:
                    await self._run_job(job, "scheduler_confirm_conflicts", self._make_confirm_conflicts())
            elif name == "review_unresolved_conflicts":
                if self.lifecycle_service is not None:
                    await self._run_job(job, "scheduler_review_unresolved_conflicts", self._make_review_unresolved_conflicts())
            elif name == "refresh_structure_graphs":
                await self._run_job(job, "scheduler_refresh_structure_graphs", self._make_refresh_structure_graphs())
            elif name == "sync_experience_counters":
                await self._run_job(job, "scheduler_sync_experience_counters", self._make_sync_experience_counters())
            elif name == "sync_verifiers":
                await self._run_job(job, "scheduler_sync_verifiers", self._make_sync_verifiers())
            elif name == "repair_source_embeddings":
                await self._run_job(
                    job, "scheduler_repair_source_embeddings", self._make_repair_source_embeddings()
                )
            elif name == "consolidate_personal_memory":
                await self._run_job(job, "scheduler_consolidate_personal_memory", self._make_consolidate_personal_memory())
            elif name == "consolidate_lifecycle":
                if self.lifecycle_service is not None:
                    await self._run_job(job, "scheduler_consolidate_lifecycle", self._make_consolidate_lifecycle())
            elif name == "decay_lifecycle":
                if self.lifecycle_service is not None:
                    await self._run_job(job, "scheduler_decay_lifecycle", self._make_decay_lifecycle())
            elif name == "prune_telemetry_tables":
                await self._run_job(
                    job, "scheduler_prune_telemetry_tables", self._make_prune_telemetry_tables()
                )
            elif name == "erasure_twin_compensation":
                await self._run_job(
                    job,
                    "scheduler_erasure_twin_compensation",
                    erasure_twin_compensation(self.graph_adapter),
                )
            elif name == "erasure_fence_orphans":
                await self._run_job(
                    job,
                    "scheduler_erasure_fence_orphans",
                    erasure_fence_orphans(self.graph_adapter),
                )
            elif name == "derived_rederive":
                await self._run_job(
                    job,
                    "scheduler_derived_rederive",
                    derived_rederive(
                        self.graph_adapter,
                        getattr(self.lifecycle_service, "llm", None),
                        embedder=getattr(self.lifecycle_service, "graphiti_client", None),
                    ),
                )
            elif name == "sidecar_compaction":
                await self._run_job(job, "scheduler_sidecar_compaction", sidecar_compaction())
            elif name == "prune_telemetry_revisions":
                await self._run_job(
                    job, "scheduler_prune_telemetry_revisions", self._make_prune_telemetry_revisions()
                )
            elif name in self._retained_jobs:
                resolver = self._retained_jobs[name]
                await self._run_job(job, f"scheduler_{name}", self._resolve_retained(resolver, f"scheduler_{name}"))
                job.retired = resolver.done
            elif name in self._projection_jobs:
                operation = f"scheduler_{name}"
                await self._run_job(
                    job, operation, self._reconcile_projection(self._projection_jobs[name], operation)
                )

    async def _resolve_retained(self, resolver: RetainedWorkResolver, operation: str) -> dict[str, object]:
        """One slice of the retained-work pass; it stops between items on shutdown or lease loss."""
        if resolver.done:
            return resolver.report.as_dict()

        def should_stop() -> bool:
            return self._stop_event.is_set() or (
                self._lease_supervision_active() and not self._lease_is_provable()
            )

        with revocation_scope(self._lease_is_provable):
            try:
                report = await asyncio.to_thread(resolver.run, should_stop=should_stop, budget_s=_RETAINED_SLICE_S)
            except SagaOwnershipRevoked as exc:
                raise _LeaseLostDuringJob(operation) from exc
        return report.as_dict()

    async def _reconcile_projection(
        self, worker: ProjectionReconciler, operation: str,
    ) -> dict[str, object]:
        def require_lease() -> None:
            # Check inside the thread, in case executor saturation delayed dispatch.
            if not self._lease_is_provable():
                raise _LeaseLostDuringJob(operation)

        def pending() -> tuple[ProjectionWorkToken, ...]:
            require_lease()
            return worker.pending_tokens(limit=_PROJECTION_BATCH_SIZE)

        def commit(token: ProjectionWorkToken) -> None:
            require_lease()
            worker.commit_tokens((token,), operation_id=operation)

        applied = superseded = 0
        # to_thread propagates this predicate to the repository, including its retry loop.
        with revocation_scope(self._lease_is_provable):
            try:
                for token in await asyncio.to_thread(pending):
                    if self._stop_event.is_set():
                        break
                    try:
                        # Send one transaction at a time so cancellation cannot leave a batch running.
                        await asyncio.to_thread(commit, token)
                    except (ProjectionWorkAlreadyCompletedError, StaleProjectionWorkError):
                        superseded += 1
                    else:
                        applied += 1
            except SagaOwnershipRevoked as exc:
                raise _LeaseLostDuringJob(operation) from exc
        return {"applied": applied, "superseded": superseded}

    # ------------------------------------------------------------------
    # Job wrapper — shared timing, telemetry, and state bookkeeping
    # ------------------------------------------------------------------

    def _lease_supervision_active(self) -> bool:
        """Whether lease ownership governs this job run at all.

        A scheduler that has never established ownership is not a displaced owner: there is no
        second owner it could be racing, so there is nothing for the deadline to protect. That
        is the direct-invocation shape -- a job wrapper called without `start()`.

        This is not a fail-open on unknown state, because no production path runs a job without
        a prior successful acquire. Both callers were checked: `_run_due_jobs` is reachable only
        from `_run_loop`, which `start()` creates only after `try_acquire`/`force_acquire`
        succeeds; and `core.runtime._run_initial_structure_scan` -- the one caller of `_run_job`
        outside this class -- is spawned inside an `elif` on `status_snapshot()["running"]`, so
        it too runs only under a held lease and IS supervised.

        `_lease_lost` is included because `_mark_lease_lost` zeroes the deadline: without it, a
        scheduler that had just lost the lease would read as one that never held it.
        """
        return self._lease_lost or self._lease_valid_until > 0.0

    async def _wait_for_lease_loss(self) -> None:
        """Return as soon as this process can no longer prove it owns the lease.

        Two ways in. `_lease_lost_event` is the fast path: a renewal that came back False, or
        a force takeover, is a definite answer and wakes this immediately. The timeout is the
        slow path, and it is the one that matters, because the dangerous losses are silent --
        nothing fails, the deadline simply passes.
        """
        while True:
            if not self._lease_is_provable():
                return
            remaining = self._lease_valid_until - time.monotonic()
            try:
                await asyncio.wait_for(
                    self._lease_lost_event.wait(), timeout=max(0.01, remaining)
                )
            except asyncio.TimeoutError:
                # The heartbeat may have pushed the deadline out while we waited; re-check
                # rather than assuming the timeout means loss.
                continue
            return

    async def _await_job_under_lease(
        self, coro: Awaitable[dict[str, object]], operation: str
    ) -> dict[str, object]:
        """Run one job, abandoning it the moment lease ownership stops being provable.

        Before this, the between-jobs check at the top of `_run_due_jobs` was the only guard,
        so a lease lost during `await coro` stopped the NEXT job and let the current one run to
        completion -- mutating the same graph a new owner had already started maintaining.

        What this does and does not guarantee is worth being exact about. Cancellation is
        cooperative: it is delivered at the job's next await point. A job blocked inside
        `asyncio.to_thread` keeps that one worker-thread call running to completion, because
        nothing can interrupt a thread from outside. So the guarantee is a bound, not an
        eviction -- at most one already-dispatched call finishes, and no further step of the
        job begins. It also depends on the job actually reaching an await point, which is
        exactly what CF-99 restores by moving the scheduler's blocking graph calls off the
        event loop. Under a synchronously blocked loop this guard cannot run at all.
        """
        if not self._lease_supervision_active():
            return await coro
        job_task = asyncio.ensure_future(coro)
        guard = asyncio.ensure_future(self._wait_for_lease_loss())
        try:
            done, _pending = await asyncio.wait(
                {job_task, guard}, return_when=asyncio.FIRST_COMPLETED
            )
            if job_task in done:
                return job_task.result()
            job_task.cancel()
            with contextlib.suppress(BaseException):
                await job_task
            raise _LeaseLostDuringJob(operation)
        except asyncio.CancelledError:
            # This scheduler task is being torn down. Do not leave the job running detached.
            job_task.cancel()
            with contextlib.suppress(BaseException):
                await job_task
            raise
        finally:
            guard.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await guard

    async def _run_job(
        self,
        job: _JobState,
        operation: str,
        coro: Awaitable[dict[str, object]],
    ) -> None:
        job.last_started_at = _utc_now_iso()
        started = asyncio.get_running_loop().time()
        success = True
        result: dict[str, object]
        try:
            result = await self._await_job_under_lease(coro, operation)
            # #1005: opt-in. Only a job that returns the reserved key true is recorded as failed;
            # it still ran to completion and is rescheduled on its interval like any other.
            success = not (isinstance(result, dict) and result.get(JOB_FAILED_KEY) is True)
            record_mcp_event(
                kind="background",
                operation=operation,
                payload=result,
                result=result,
                duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                success=success,
                **({} if success else {"error": "job reported failure"}),
            )
        except _LeaseLostDuringJob as exc:
            # Not a job failure: the job was abandoned deliberately because a second owner may
            # already be running it. Recorded as retryable so the new owner's own scheduling is
            # the thing that retries, and kept off logger.exception -- there is no bug here to
            # read a traceback for.
            success = False
            result = {"error": str(exc), "abandoned": "lease_lost"}
            logger.warning(
                "Maintenance scheduler abandoned job %s: lease ownership no longer provable "
                "owner_id=%s",
                operation,
                self._owner_id,
            )
            record_failure_event(
                operation=operation,
                failure_stage="scheduler_lease_lost",
                classification="lease_lost",
                retryable=True,
                queue_depth=self.ingest_service.get_queue_depth(),
                error_type=type(exc).__name__,
                error=str(exc),
                traceback_text="",
            )
            record_mcp_event(
                kind="background",
                operation=operation,
                payload=result,
                duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                success=False,
                error=str(exc),
            )
        except Exception as exc:
            success = False
            result = {"error": str(exc)}
            unavailable = provider_unavailable_reason(exc)
            if unavailable is not None:
                # #743: a billing refusal or an open breaker, already reported by the breaker.
                # The job stopped and runs again next interval: no traceback, retryable.
                result["provider_unavailable"] = unavailable
                logger.warning("Maintenance scheduler job %s stopped: %s", operation, unavailable)
            else:
                logger.exception("Maintenance scheduler job %s failed", operation)
            record_failure_event(
                operation=operation,
                failure_stage="scheduler_exception",
                classification="provider_unavailable" if unavailable else "scheduler_error",
                retryable=unavailable is not None,
                queue_depth=self.ingest_service.get_queue_depth(),
                error_type=type(exc).__name__,
                error=str(exc),
                traceback_text="" if unavailable else "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                ),
            )
            record_mcp_event(
                kind="background",
                operation=operation,
                payload=result,
                duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                success=False,
                error=str(exc),
            )
        job.last_completed_at = _utc_now_iso()
        job.last_duration_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        job.last_success = success
        job.last_result = result
        job.runs += 1

    # ------------------------------------------------------------------
    # Task coroutine factories
    # ------------------------------------------------------------------

    def _make_prune_telemetry_tables(self) -> Awaitable[dict[str, object]]:
        return prune_telemetry_tables(
            observability_days=self.telemetry_observability_retention_days,
            diagnostic_days=self.telemetry_diagnostic_retention_days,
        )

    def _make_prune_telemetry_revisions(self) -> Awaitable[dict[str, object]]:
        return prune_telemetry_revisions(retention_days=self.revision_retention_days)

    def _make_recover_stale_leases(self) -> Awaitable[dict[str, object]]:
        return recover_stale_leases(self.ingest_service, recovery_limit=self.recovery_limit)

    def _make_retry_failed_enrichments(self) -> Awaitable[dict[str, object]]:
        return retry_failed_enrichments(
            self.ingest_service, self.graph_adapter, failed_retry_limit=self.failed_retry_limit,
        )

    def _make_observe_queue_health(self) -> Awaitable[dict[str, object]]:
        return observe_queue_health(self.ingest_service, self.graph_adapter)

    def _make_auto_resolve_conflicts(self) -> Awaitable[dict[str, object]]:
        assert self.lifecycle_service is not None
        return auto_resolve_conflicts(
            self.lifecycle_service,
            max_age_days=self.conflict_auto_resolve_max_age_days,
            limit=self.conflict_auto_resolve_limit,
        )

    def _make_confirm_conflicts(self) -> Awaitable[dict[str, object]]:
        assert self.lifecycle_service is not None
        return confirm_conflicts(self.lifecycle_service, limit=self.conflict_confirm_limit)

    def _make_review_unresolved_conflicts(self) -> Awaitable[dict[str, object]]:
        assert self.lifecycle_service is not None
        return review_unresolved_conflicts(
            self.lifecycle_service, limit=self.conflict_review_unresolved_limit,
        )

    def _make_refresh_structure_graphs(self) -> Awaitable[dict[str, object]]:
        return refresh_structure_graphs(self.graph_adapter)

    def _make_sync_experience_counters(self) -> Awaitable[dict[str, object]]:
        return sync_experience_counters(self.graph_adapter, embed=self.experience_embed)

    def _make_sync_verifiers(self) -> Awaitable[dict[str, object]]:
        return sync_verifiers_job(
            self.graph_adapter,
            verifier_repo=self.verifier_repo,
            verifier_context=self.verifier_context,
            embed=self.experience_embed,
        )

    def _make_repair_source_embeddings(self) -> Awaitable[dict[str, object]]:
        assert self.source_embedding_embed is not None and self.source_embedding_model_name is not None
        return repair_source_embeddings(
            self.graph_adapter,
            embed=self.source_embedding_embed,
            model_name=self.source_embedding_model_name,
            call_budget=self.source_embedding_repair_budget,
        )

    def _make_consolidate_personal_memory(self) -> Awaitable[dict[str, object]]:
        return consolidate_personal_memory(
            self.graph_adapter,
            llm_complete=self.personal_memory_llm,
            embed=self.experience_embed,
            k=self.personal_memory_k,
            call_budget=self.personal_memory_call_budget,
            enable_scalar_state=self.scalar_state_enabled,
            scalar_state_perceiver_version=self.scalar_state_perceiver_version,
            scalar_reconcile_attribute=self.scalar_reconcile_attribute,
            scalar_reconcile_scope=self.scalar_reconcile_scope,
            scalar_reconcile_subject=self.scalar_reconcile_subject,
            scalar_threshold=self.scalar_threshold,
            scalar_embed_version=self.experience_embed_version,
            scalar_history_enabled=self.scalar_history_enabled,
            scalar_approximate_enabled=self.scalar_approximate_enabled,
            scalar_evaluation_receipts_enabled=self.scalar_evaluation_receipts_enabled,
            enable_counting=self.counting_enabled,
            counting_perceiver_version=self.counting_perceiver_version,
            counting_extract_v2=self.counting_extract_v2,
            counting_match=self.counting_match,
            counting_lease_seconds=self.counting_lease_seconds,
        )

    async def _make_consolidate_lifecycle(self) -> dict[str, object]:
        assert self.lifecycle_service is not None
        result = await self.lifecycle_service.recover_orphans()
        return {
            "promoted": result.promoted,
            "deleted": result.deleted,
            "demoted": result.demoted,
            "conflicts_detected": result.conflicts_detected,
            "skipped_pending": result.skipped_pending,
            "orphan_episodes_cleaned": result.orphan_episodes_cleaned,
            "merge_errors": result.merge_errors,
        }

    async def _make_decay_lifecycle(self) -> dict[str, object]:
        assert self.lifecycle_service is not None
        result = await self.lifecycle_service.apply_decay()
        return {
            "edge_counts_synced": result.edge_counts_synced,
            "sharpness_recalculated": result.sharpness_recalculated,
            "compressed": result.compressed,
            "deleted": result.deleted,
            "edges_bridged": result.edges_bridged,
            "orphan_subgraphs_cleaned": result.orphan_subgraphs_cleaned,
        }

    # ------------------------------------------------------------------
    # Backward-compat delegators (used by tests)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_timestamp(value: object | None) -> datetime | None:
        from menhir.services.scheduler_tasks import _parse_timestamp
        return _parse_timestamp(value)

    @staticmethod
    def compute_failed_retry_delay_s(processing_attempts: object | None) -> int:
        return compute_failed_retry_delay_s(processing_attempts)

    async def _retry_process_candidate(
        self, row: dict, max_attempts: int, now: datetime,
    ) -> str:
        from menhir.services.scheduler_tasks import retry_process_candidate
        return await retry_process_candidate(
            self.graph_adapter, self.ingest_service, row, max_attempts, now,
        )

    async def _run_recover_stale_leases(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_recover_stale_leases", self._make_recover_stale_leases())

    async def _run_retry_failed_enrichments(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_retry_failed_enrichments", self._make_retry_failed_enrichments())

    async def _run_observe_queue_health(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_queue_health", self._make_observe_queue_health())

    async def _run_auto_resolve_conflicts(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_auto_resolve_conflicts", self._make_auto_resolve_conflicts())

    async def _run_confirm_conflicts(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_confirm_conflicts", self._make_confirm_conflicts())

    async def _run_review_unresolved_conflicts(self, job: _JobState) -> None:
        await self._run_job(job, "scheduler_review_unresolved_conflicts", self._make_review_unresolved_conflicts())


@dataclass
class _ProjectionLane(MaintenanceScheduler):
    """Run one installed definition/version under its own lease and job loop."""

    worker: ProjectionReconciler = field(kw_only=True, repr=False)
    retained: RetainedWorkResolver | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.retained is not None and not self.retained.done:
            # Registered first, so a starting lane begins the pass before its first reconcile.
            retained_name = f"resolve_retained_projection:{self.worker.definition_id}"
            self._retained_jobs[retained_name] = self.retained
            self._jobs[retained_name] = _JobState(interval_s=_RETAINED_INTERVAL_S)
        name = f"reconcile_projection:{self.worker.definition_id}"
        self._projection_jobs[name] = self.worker
        self._jobs[name] = _JobState(interval_s=_PROJECTION_INTERVAL_S)
