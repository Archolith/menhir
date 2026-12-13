"""Startup, standby, and stop lifecycle.

Part of MaintenanceScheduler; composed by menhir.services.maintenance_scheduler.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from menhir.services.scheduler_lease import (
    _utc_now_iso, clear_local_scheduler, register_local_scheduler,
)
from menhir.services.maintenance_scheduler_core import logger, _JobState

class MaintenanceStartupMixin:
    """Startup, standby, and stop lifecycle."""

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
