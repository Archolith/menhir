"""Zero-extension parity (#727 A0): with no extensions, the built-in View kinds and the maintenance
scheduler's job set are exactly today's. Pinned from current code on main 9c9f7a5e."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from menhir.extensions import RuntimeExtensions
from menhir.infrastructure.view_kind_registry import resolve_view_kinds
from menhir.infrastructure.view_repository import ViewRepository
from menhir.services.maintenance_scheduler import MaintenanceScheduler
from menhir.services.scheduler_lease import SchedulerLeaseStore

BUILTIN_KIND_CLASSES = {
    "counter": "CounterKind",
    "timeline": "TimelineKind",
    "admission_audit": "AdmissionAuditKind",
    "scalar_state": "ScalarStateKind",
    "scalar_history": "ScalarHistoryKind",
}

# Default-constructed scheduler (every flag at its dataclass default), pinned from current code.
BASELINE_JOB_NAMES = [
    "auto_resolve_conflicts",
    "confirm_conflicts",
    "derived_rederive",
    "erasure_fence_orphans",
    "erasure_retry",
    "erasure_twin_compensation",
    "fill_large_projects",
    "observe_queue_health",
    "prune_telemetry_revisions",
    "prune_telemetry_tables",
    "recover_stale_leases",
    "refresh_structure_graphs",
    "retry_failed_enrichments",
    "review_unresolved_conflicts",
    "sidecar_compaction",
    "sync_experience_counters",
]


def _names(kinds) -> dict[str, str]:
    return {name: type(kind).__name__ for name, kind in kinds.items()}


def test_builtin_kinds_map_names_to_classes():
    assert _names(ViewRepository.KINDS) == BUILTIN_KIND_CLASSES
    assert list(ViewRepository.KINDS) == list(BUILTIN_KIND_CLASSES)


def test_resolve_view_kinds_none_returns_builtins():
    resolved = resolve_view_kinds(ViewRepository.KINDS, None)
    assert _names(resolved) == BUILTIN_KIND_CLASSES
    assert resolved is not ViewRepository.KINDS


def test_empty_runtime_extensions_add_nothing():
    ext = RuntimeExtensions(())
    assert not ext
    assert _names(ext.view_kinds) == BUILTIN_KIND_CLASSES
    assert ext.projection_workers() == ()


def test_scheduler_with_no_extensions_has_no_projection_lanes(tmp_path: Path):
    scheduler = MaintenanceScheduler(
        ingest_service=SimpleNamespace(get_queue_depth=lambda: 0),
        graph_adapter=SimpleNamespace(),
        lease_store=SchedulerLeaseStore(db_path=tmp_path / "scheduler.db"),
        projection_workers=RuntimeExtensions(()).projection_workers(),
    )
    assert scheduler._projection_lanes == ()
    assert scheduler._projection_jobs == {}
    assert sorted(scheduler._jobs) == BASELINE_JOB_NAMES
    assert not [n for n in scheduler.status_snapshot()["jobs"] if n.startswith("reconcile_projection:")]
