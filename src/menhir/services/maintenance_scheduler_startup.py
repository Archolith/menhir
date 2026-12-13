"""Startup, standby, and stop lifecycle.

Part of MaintenanceScheduler; composed by menhir.services.maintenance_scheduler.
"""

from __future__ import annotations

import asyncio
import contextlib
from menhir.services.scheduler_lease import clear_local_scheduler
from menhir.services.maintenance_scheduler_core import logger

class MaintenanceStartupMixin:
    """Startup, standby, and stop lifecycle."""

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
