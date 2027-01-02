"""Job loop, lease supervision, and job execution.

Part of MaintenanceScheduler; composed by menhir.services.maintenance_scheduler.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import traceback
from datetime import datetime, timezone
from typing import Awaitable
from menhir.domain.projection_lifecycle import (
    ProjectionWorkAlreadyCompletedError, ProjectionWorkToken, StaleProjectionWorkError,
)
from menhir.infrastructure.circuit_breaker import provider_unavailable_reason
from menhir.infrastructure.graph_backend import SagaOwnershipRevoked, revocation_scope
from menhir.infrastructure.openai_rate_limit import provider_error_code
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.telemetry import record_failure_event, record_mcp_event
from menhir.services.projection_reconciliation import ProjectionReconciler
from menhir.services.scheduler_lease import _utc_now_iso
from menhir.services.scheduler_protocols import JOB_FAILED_KEY
from menhir.services.scheduler_tasks import (
    advance_candidate_approvals, derived_rederive, erasure_fence_orphans, erasure_retry,
    erasure_twin_compensation, sidecar_compaction,
)
from menhir.services.structure_fill import fill_large_projects
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.services.projection_upgrade import RetainedWorkResolver
from menhir.services.maintenance_scheduler_core import (
    logger, _PROJECTION_BATCH_SIZE, _RETAINED_SLICE_S, _LeaseLostDuringJob, _JobState,
)

def _commit_projection(worker: ProjectionReconciler, token: ProjectionWorkToken, operation: str) -> str:
    """Commit one token and name what happened to it."""
    try:
        worker.commit_tokens((token,), operation_id=operation)
    except (ProjectionWorkAlreadyCompletedError, StaleProjectionWorkError):
        return "superseded"
    except CopyFenced:
        # An erase in this token's namespace. The token stays pending for a later run; stopping the
        # batch here would hold back every namespace after it.
        return "refused"
    return "applied"


def _failure_error_text(exc: BaseException) -> str:
    """Content-free failure label: the exception class name, plus the provider error code when
    that names more than the class."""
    name = type(exc).__name__
    code = provider_error_code(exc)
    if not code or code == name:
        return name
    if code.startswith(f"{name}:"):
        return code
    return f"{name}:{code}"


def _traceback_frames_only(exc: BaseException) -> str:
    """Traceback frames of ``exc`` and its chained causes, with no exception message lines.

    Frames show file, line, function and the program's own source line; the exception message
    is left out and each exception is named by its class alone.
    """
    lines: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        frames = traceback.StackSummary.extract(
            traceback.walk_tb(current.__traceback__), lookup_lines=False
        )
        if frames:
            lines.append("Traceback (most recent call last):\n")
            lines.extend(frames.format())
        lines.append(f"{type(current).__name__}\n")
        for chained in (current.__cause__, current.__context__):
            if chained is not None:
                pending.append(chained)
    return "".join(lines)


class MaintenanceRunLoopMixin:
    """Job loop, lease supervision, and job execution."""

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
            elif name == "fill_large_projects":
                await self._run_job(
                    job,
                    "scheduler_fill_large_projects",
                    fill_large_projects(self.graph_adapter, should_stop=self._should_stop_between_items),
                )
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
            elif name == "erasure_retry":
                await self._run_job(
                    job,
                    "scheduler_erasure_retry",
                    erasure_retry(self.graph_adapter, should_stop=self._should_stop_between_items),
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
            elif name == "advance_candidate_approvals":
                await self._run_job(
                    job,
                    "scheduler_advance_candidate_approvals",
                    advance_candidate_approvals(self.candidate_service, self.graph_adapter),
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

    def _should_stop_between_items(self) -> bool:
        """Whether a threaded job must start no further item: shutdown or lease loss."""
        return self._stop_event.is_set() or (
            self._lease_supervision_active() and not self._lease_is_provable()
        )

    async def _resolve_retained(self, resolver: RetainedWorkResolver, operation: str) -> dict[str, object]:
        """One slice of the retained-work pass; it stops between items on shutdown or lease loss."""
        if resolver.done:
            return resolver.report.as_dict()

        with revocation_scope(self._lease_is_provable):
            try:
                report = await asyncio.to_thread(
                    resolver.run,
                    should_stop=self._should_stop_between_items,
                    budget_s=_RETAINED_SLICE_S,
                )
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

        def commit(token: ProjectionWorkToken) -> str:
            require_lease()
            return _commit_projection(worker, token, operation)

        counts = {"applied": 0, "superseded": 0}
        # to_thread propagates this predicate to the repository, including its retry loop.
        with revocation_scope(self._lease_is_provable):
            try:
                for token in await asyncio.to_thread(pending):
                    if self._stop_event.is_set():
                        break
                    # Send one transaction at a time so cancellation cannot leave a batch running.
                    outcome = await asyncio.to_thread(commit, token)
                    counts[outcome] = counts.get(outcome, 0) + 1
            except SagaOwnershipRevoked as exc:
                raise _LeaseLostDuringJob(operation) from exc
        return dict(counts)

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
            error_text = _failure_error_text(exc)
            result = {"error": error_text}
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
                error=error_text,
                traceback_text="" if unavailable else _traceback_frames_only(exc),
            )
            record_mcp_event(
                kind="background",
                operation=operation,
                payload=result,
                duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                success=False,
                error=error_text,
            )
        job.last_completed_at = _utc_now_iso()
        job.last_duration_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        job.last_success = success
        job.last_result = result
        job.runs += 1
