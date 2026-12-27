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
from typing import TYPE_CHECKING, Any, Awaitable, Callable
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
    advance_candidate_approvals,
    derived_rederive,
    erasure_fence_orphans,
    erasure_retry,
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

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.maintenance_scheduler.
from menhir.services.maintenance_scheduler_core import (
    logger, _PROJECTION_BATCH_SIZE, _PROJECTION_INTERVAL_S, _RETAINED_SLICE_S, _RETAINED_INTERVAL_S, _LeaseLostDuringJob, _JobState,
)
from menhir.services.maintenance_scheduler_startup import MaintenanceStartupMixin
from menhir.services.maintenance_scheduler_lease import MaintenanceLeaseMixin
from menhir.services.maintenance_scheduler_runloop import MaintenanceRunLoopMixin
from menhir.services.maintenance_scheduler_jobs import MaintenanceJobsMixin

__all__ = [
    'logger',
    '_PROJECTION_BATCH_SIZE',
    '_PROJECTION_INTERVAL_S',
    '_RETAINED_SLICE_S',
    '_RETAINED_INTERVAL_S',
    '_LeaseLostDuringJob',
    '_JobState',
    'advance_candidate_approvals',
    'MaintenanceScheduler',
    '_ProjectionLane',
    'annotations',
    'asyncio',
    'contextlib',
    'logging',
    'os',
    'socket',
    'time',
    'traceback',
    'dataclass',
    'field',
    'datetime',
    'timezone',
    'TYPE_CHECKING',
    'Awaitable',
    'Callable',
    'uuid4',
    'ProjectionWorkAlreadyCompletedError',
    'ProjectionWorkToken',
    'StaleProjectionWorkError',
    'provider_unavailable_reason',
    'SagaOwnershipRevoked',
    'revocation_scope',
    'record_failure_event',
    'record_mcp_event',
    'ProjectionReconciler',
    'SchedulerLeaseStore',
    '_utc_now_iso',
    'clear_local_scheduler',
    'register_local_scheduler',
    'JOB_FAILED_KEY',
    'SchedulerGraphAdapter',
    'SchedulerIngestService',
    'SchedulerLeaseStoreProtocol',
    'SchedulerLifecycleService',
    'derived_rederive',
    'erasure_fence_orphans',
    'erasure_retry',
    'erasure_twin_compensation',
    'prune_telemetry_tables',
    'auto_resolve_conflicts',
    'compute_failed_retry_delay_s',
    'confirm_conflicts',
    'observe_queue_health',
    'recover_stale_leases',
    'sidecar_compaction',
    'refresh_structure_graphs',
    'review_unresolved_conflicts',
    'prune_telemetry_revisions',
    'retry_failed_enrichments',
    'consolidate_personal_memory',
    'sync_experience_counters',
    'sync_verifiers_job',
    'repair_source_embeddings',
    'RetainedWorkResolver',
]


@dataclass
class MaintenanceScheduler(
    MaintenanceStartupMixin,
    MaintenanceLeaseMixin,
    MaintenanceRunLoopMixin,
    MaintenanceJobsMixin,
):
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
    structure_fill_enabled: bool = True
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
    # When set, the advance_candidate_approvals job resumes mention-form candidate approvals.
    candidate_service: Any = None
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
            if self.structure_fill_enabled:
                self._jobs["fill_large_projects"] = _JobState(interval_s=60.0)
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
        # Finish erases that did not (ADR 0028 decision 6), in every reconcile startup mode.
        self._jobs["erasure_retry"] = _JobState(interval_s=60.0)
        # Rewrite or drop facts/entities an erasure flagged rederive_pending.
        self._jobs["derived_rederive"] = _JobState(interval_s=900.0)
        if self.candidate_service is not None:
            self._jobs["advance_candidate_approvals"] = _JobState(interval_s=60.0)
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
