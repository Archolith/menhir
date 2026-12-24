"""Standalone task functions for the maintenance scheduler.

Each function performs one scheduler job and returns a result dict.
The scheduler orchestrator wraps these with timing, telemetry, and
job-state bookkeeping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from menhir.infrastructure import consolidation_audit as _audit
from menhir.infrastructure.episode_lifecycle import TRANSIENT_RETRY_CAP, twin_link_completed
from menhir.infrastructure.episode_repository import is_recoverable_context_window_error
from menhir.infrastructure.memory_queries import STALE_PENDING_CONFLICT_SECONDS
from menhir.infrastructure.telemetry import record_failure_event
from menhir.services.enrichment_failures import (
    classify_enrichment_failure,
    is_budget_refusal,
    is_session_window_refusal,
)
from menhir.services.counting_consolidation import (
    CountingConsolidationConfig,
    effective_counting_perceiver_version,
    run_counting_consolidation,
    sweep_counting_flag_state,
)
from menhir.services.failure_counter_bridge import sync_failure_counters
from menhir.services.lane_outcomes import lane_outcomes
from menhir.services.instability_counter_bridge import sync_instability_counters
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
    select_scalar_targets,
)
from menhir.services.scheduler_protocols import (
    SchedulerGraphAdapter,
    SchedulerIngestService,
    SchedulerLifecycleService,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.scheduler_tasks.
from menhir.services.scheduler_tasks_core import (
    logger, _NEVER_RETRIED_CLASSIFICATIONS, _PENDING_CONFLICT_WARN_S,
)
from menhir.services.scheduler_tasks_queue import (
    _parse_timestamp, compute_failed_retry_delay_s, recover_stale_leases, observe_queue_health,
)
from menhir.services.scheduler_tasks_conflicts import (
    auto_resolve_conflicts, confirm_conflicts, review_unresolved_conflicts, retry_process_candidate, retry_failed_enrichments,
)
from menhir.services.scheduler_tasks_counters import sync_experience_counters, sync_verifiers_job
from menhir.services.scheduler_tasks_consolidate import _CallCounter, consolidate_personal_memory
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals
from menhir.services.scheduler_tasks_structure import refresh_structure_graphs
from menhir.services.scheduler_tasks_telemetry import (
    _REAL_PROJECT_INDEX_PATH, _PROJECT_INDEX_PATH, _is_real_index_under_pytest, _write_project_index, prune_telemetry_tables, erasure_twin_compensation, erasure_fence_orphans, erasure_retry, sidecar_compaction, derived_rederive, prune_telemetry_revisions,
)

__all__ = [
    'logger',
    '_parse_timestamp',
    'compute_failed_retry_delay_s',
    'recover_stale_leases',
    '_NEVER_RETRIED_CLASSIFICATIONS',
    '_PENDING_CONFLICT_WARN_S',
    'observe_queue_health',
    'auto_resolve_conflicts',
    'confirm_conflicts',
    'review_unresolved_conflicts',
    'retry_process_candidate',
    'retry_failed_enrichments',
    'sync_experience_counters',
    'sync_verifiers_job',
    '_CallCounter',
    'consolidate_personal_memory',
    'advance_candidate_approvals',
    'refresh_structure_graphs',
    '_REAL_PROJECT_INDEX_PATH',
    '_PROJECT_INDEX_PATH',
    '_is_real_index_under_pytest',
    '_write_project_index',
    'prune_telemetry_tables',
    'erasure_twin_compensation',
    'erasure_fence_orphans',
    'erasure_retry',
    'sidecar_compaction',
    'derived_rederive',
    'prune_telemetry_revisions',
    'annotations',
    'asyncio',
    'json',
    'logging',
    'os',
    'datetime',
    'timezone',
    'Path',
    'Callable',
    'uuid4',
    '_audit',
    'TRANSIENT_RETRY_CAP',
    'twin_link_completed',
    'is_recoverable_context_window_error',
    'STALE_PENDING_CONFLICT_SECONDS',
    'record_failure_event',
    'classify_enrichment_failure',
    'is_budget_refusal',
    'is_session_window_refusal',
    'CountingConsolidationConfig',
    'effective_counting_perceiver_version',
    'run_counting_consolidation',
    'sweep_counting_flag_state',
    'sync_failure_counters',
    'lane_outcomes',
    'sync_instability_counters',
    'ScalarConsolidationConfig',
    'run_scalar_consolidation',
    'select_scalar_targets',
    'SchedulerGraphAdapter',
    'SchedulerIngestService',
    'SchedulerLifecycleService',
]
