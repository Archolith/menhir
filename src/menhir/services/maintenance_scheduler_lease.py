"""Lease status, renewal, and heartbeat.

Part of MaintenanceScheduler; composed by menhir.services.maintenance_scheduler.
"""

from __future__ import annotations

import asyncio
import time
from menhir.services.scheduler_lease import clear_local_scheduler
from menhir.services.maintenance_scheduler_core import logger

class MaintenanceLeaseMixin:
    """Lease status, renewal, and heartbeat."""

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
