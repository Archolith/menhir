"""Scalar View rebuild for ``menhir ingest-apply --stage projections`` (ADR 0011 phase 4).

Authority. The dry run lists in-scope subjects with a typed assertion or a current scalar View
and prints a manifest SHA over the snapshot identity, scope, pinned ``as_of``, the settings that
shape the fold (counting, count match, scalar history) and the target set. ``--apply`` refuses
unless the live listing reproduces it (first run) or the journal holds it (resume).

Work goes through the existing ``ViewProjectionRepair`` queue: one receipt per (kind, namespace,
subject), keyed by the manifest SHA, claimed under a token lease and completed only while the
namespace fence generation is unchanged. The run claims only its own receipts. It is APPLIED only
when every approved receipt is complete.

Receipt creation is fenced: a batch whose target namespace lists an erase creates nothing and the
run is refused (re-run the same command after the erase). The rest is not fenced: the scalar View
writer does not check the erasure fence, so a rebuild racing an
erasure of the same subject could write a View from assertions being erased. Scope is re-read
before every pass and the command requires ``--offline-snapshot``; that attestation (no runtime,
so no erasure) is what closes the race, not this code.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore, LeaseLost
from menhir.infrastructure.view_projection_repair import ScalarReceiptsFenced
from menhir.services.ingest_apply import (
    ApplyRefused,
    _digest,
    _reapplied_message,
    check_scope,
    release_on_error,
)
from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS

MANIFEST_KIND = "menhir-ingest-apply/1"
STAGE = "projections"
MODE = "rebuild_scalar_views"
#: Receipts claimed per pass.
PASS_SIZE = 50
#: Receipt lease; one pass of scalar folds finishes well inside it.
LEASE_SECONDS = 300
#: Targets per receipt-producing statement; the lease is renewed between batches.
RECEIPT_BATCH = 500
#: Passes in a row that claim work but complete none before the run stops.
MAX_IDLE_PASSES = 2
_SEP = "\x1f"


def pinned_as_of(value: str) -> datetime:
    """Parse ``--as-of``: an ISO timestamp with an explicit offset, normalised to UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ApplyRefused(f"--as-of is not an ISO timestamp: {error}") from None
    if parsed.tzinfo is None:
        raise ApplyRefused("--as-of needs an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


def fold_settings(*, counting_enabled: bool, count_match: bool, scalar_history: bool) -> dict:
    return {
        "counting_enabled": bool(counting_enabled),
        "count_match": bool(count_match),
        "scalar_history": bool(scalar_history),
    }


def kinds(settings: dict) -> list[str]:
    return ["scalar_state", "scalar_history"] if settings["scalar_history"] else ["scalar_state"]


def list_targets(repairs: Any, namespaces: list[str], settings: dict) -> list[str]:
    subjects = repairs.list_scalar_rebuild_subjects(namespaces)
    return sorted(
        _SEP.join((kind, s["namespace"], s["subject_uuid"]))
        for s in subjects
        for kind in kinds(settings)
    )


def parse_target(target: str) -> dict[str, str]:
    kind, namespace, subject_uuid = target.split(_SEP)
    return {"kind": kind, "namespace": namespace, "subject_uuid": subject_uuid}


def build_manifest(
    *, snapshot: dict, namespaces: list[str], as_of: datetime, settings: dict, targets: list[str]
) -> dict[str, Any]:
    return {
        "kind": MANIFEST_KIND,
        "stage": STAGE,
        "mode": MODE,
        "snapshot": snapshot,
        "namespaces": sorted(set(namespaces)),
        "as_of": as_of.isoformat(),
        "settings": settings,
        "stage_version": DECLARED_STAGE_VERSIONS[STAGE],
        "targets": sorted(set(targets)),
    }


def run_identity(*, snapshot: dict, namespaces: list[str], as_of: datetime, settings: dict) -> str:
    """What a resume must match: everything in the manifest except the target list."""
    return _digest({
        "snapshot": snapshot,
        "namespaces": sorted(set(namespaces)),
        "as_of": as_of.isoformat(),
        "settings": settings,
        "stage_version": DECLARED_STAGE_VERSIONS[STAGE],
    })


def dry_run(
    repairs: Any, scope_repo: Any, *, snapshot: dict, namespaces: list[str],
    as_of: datetime, settings: dict,
) -> dict[str, Any]:
    """List the targets. Writes nothing."""
    state = scope_repo.reembed_scope_state(namespaces)
    targets = list_targets(repairs, namespaces, settings)
    manifest = build_manifest(
        snapshot=snapshot, namespaces=namespaces, as_of=as_of, settings=settings, targets=targets
    )
    by_kind: dict[str, int] = {}
    by_namespace: dict[str, int] = {}
    for target in targets:
        parts = parse_target(target)
        by_kind[parts["kind"]] = by_kind.get(parts["kind"], 0) + 1
        by_namespace[parts["namespace"]] = by_namespace.get(parts["namespace"], 0) + 1
    return {
        "dry_run": True,
        "stage": STAGE,
        "mode": MODE,
        "as_of": as_of.isoformat(),
        "settings": settings,
        "manifest_sha256": _digest(manifest),
        "targets": len(targets),
        "targets_by_kind": dict(sorted(by_kind.items())),
        "targets_by_namespace": dict(sorted(by_namespace.items())),
        "model_calls": 0,
        "scope_state": state,
    }


@dataclass
class ProjectionReport:
    manifest_sha256: str
    state: str = "APPLYING"
    stopped: str | None = None
    receipts_created: int = 0
    rebuilds: int = 0
    complete: int = 0
    failed: int = 0
    terminal: int = 0
    lost_claim: int = 0
    refused: int = 0
    excluded_namespaces: list[str] = field(default_factory=list)
    receipt_status: dict[str, int] = field(default_factory=dict)
    remaining: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _all_complete(counts: dict[str, int], targets: list[str]) -> bool:
    return counts.get("complete", 0) == len(targets) and sum(counts.values()) == len(targets)


def apply(
    repairs: Any,
    scope_repo: Any,
    store: IngestApplyRunStore,
    service: Any,
    *,
    approval_sha256: str,
    snapshot: dict,
    namespaces: list[str],
    as_of: datetime,
    settings: dict,
    max_rebuilds: int,
    owner_token: str,
    progress: Callable[[ProjectionReport], None] | None = None,
) -> ProjectionReport:
    if max_rebuilds < 0:
        raise ApplyRefused("--max-rebuilds must be zero or more")
    check_scope(scope_repo, namespaces)
    identity = run_identity(
        snapshot=snapshot, namespaces=namespaces, as_of=as_of, settings=settings
    )
    existing = store.get(approval_sha256)
    if existing is None:
        targets = list_targets(repairs, namespaces, settings)
        manifest = build_manifest(
            snapshot=snapshot, namespaces=namespaces, as_of=as_of, settings=settings,
            targets=targets,
        )
        if _digest(manifest) != approval_sha256:
            raise ApplyRefused(
                "the live targets, scope, as_of, settings or snapshot differ from the approved "
                "manifest; re-run the dry run and approve its SHA"
            )
        targets = manifest["targets"]
    else:
        targets = list(existing["targets"])
    run = store.begin(
        manifest_sha256=approval_sha256, snapshot_sha256=identity, stage=STAGE,
        model="scalar-rebuild", targets=targets, owner_token=owner_token,
    )
    report = ProjectionReport(manifest_sha256=approval_sha256)
    if run.get("state") == "APPLIED":
        # The journal is not proof: a re-restored copy keeps the store identity and the SHA.
        counts = repairs.receipt_status_counts(approval_sha256)
        if not _all_complete(counts, targets):
            raise ApplyRefused(
                _reapplied_message(approval_sha256, len(targets) - counts.get("complete", 0))
            )
        report.state, report.remaining = "APPLIED", 0
        return report

    def beat() -> None:
        store.heartbeat(approval_sha256, owner_token)

    try:
        if run.get("receipts_produced"):
            # Receipts this run created are gone (an erasure purge deletes them in its scope).
            # Recreating them would rebuild against a graph the approval no longer describes.
            counts = repairs.receipt_status_counts(approval_sha256)
            missing = len(targets) - sum(counts.values())
            if missing > 0:
                raise ApplyRefused(
                    f"{missing} receipt(s) of run {approval_sha256[:12]} are gone from the "
                    "graph (erased or purged since it started); re-run the dry run and approve "
                    "its SHA"
                )
            pending: list[str] = []  # all receipts exist, so there is nothing to create
        else:
            # A resume of a run that stopped before its receipts were done (an erase, a crash):
            # an erase may have removed approved subjects since, and a receipt must not bring
            # their ids back. Subjects that appeared since are not part of this run.
            gone = set(targets) - set(list_targets(repairs, namespaces, settings))
            if gone:
                raise ApplyRefused(
                    f"{len(gone)} approved target(s) of run {approval_sha256[:12]} are gone from "
                    "the graph (erased or merged since the dry run); re-run the dry run and approve its SHA"
                )
            pending = targets
        # Idempotent: receipts already written by an earlier attempt are found, not duplicated.
        parsed = [parse_target(t) for t in pending]
        try:
            for start in range(0, len(parsed), RECEIPT_BATCH):
                beat()
                report.receipts_created += repairs.produce_scalar_rebuild_receipts(
                    operation_id=approval_sha256, targets=parsed[start:start + RECEIPT_BATCH]
                )
            store.mark_receipts_produced(approval_sha256, owner_token)
        except LeaseLost:
            report.stopped, report.state = "lease_lost", "LEASE_LOST"
            return report
        except ScalarReceiptsFenced:
            # Not marked receipts_produced; the outer handler releases the lease, so the same
            # command resumes. Batches already written are found again and create nothing.
            raise ApplyRefused(
                "an erase is in progress in a namespace of this run; some receipts may already "
                "have been created. Once the erase has finished, run the same command again; if the "
                "erase removed a subject of this run, that asks for a new dry run"
            ) from None
        excluded: set[str] = set()
        idle = 0
        try:
            while True:
                if report.rebuilds >= max_rebuilds:
                    report.stopped = "rebuild_budget"
                    break
                beat()  # the scope read and the pass itself must not outlive the lease
                state = scope_repo.reembed_scope_state(namespaces)
                excluded |= {ns for ns, s in state.items() if s["erasing"]}
                live = [ns for ns in namespaces if ns not in excluded]
                if not live:
                    report.stopped = "erasure"
                    break
                summary = service.run_pending(
                    owner_id=owner_token,
                    limit=min(PASS_SIZE, max_rebuilds - report.rebuilds),
                    lease_seconds=LEASE_SECONDS,
                    namespaces=live,
                    operation_id=approval_sha256,
                    as_of=as_of,
                )
                claimed = int(summary["claimed"])
                if claimed == 0:
                    break
                report.rebuilds += claimed
                report.complete += int(summary["complete"])
                report.failed += int(summary["failed"])
                report.terminal += int(summary["terminal_not_rebuildable"])
                report.lost_claim += int(summary["lost_claim"])
                # Claims the erase fence refused (released, so they stay claimable). The key is
                # present only when there were any; a pass with nothing complete counts as idle.
                refused = int(summary.get("refused", 0))
                report.refused += refused
                store.record_batch(
                    approval_sha256, owner_token, calls=claimed,
                    written=int(summary["complete"]), failed=int(summary["failed"]),
                    empty=int(summary["terminal_not_rebuildable"]),
                    refused=int(summary["lost_claim"]) + refused,
                )
                if progress is not None:
                    progress(report)
                idle = idle + 1 if int(summary["complete"]) == 0 else 0
                if idle >= MAX_IDLE_PASSES:
                    report.stopped = "rebuild_failing"
                    break
        except LeaseLost:
            report.stopped, report.state = "lease_lost", "LEASE_LOST"
            report.excluded_namespaces = sorted(excluded)
            return report

        counts = repairs.receipt_status_counts(approval_sha256)
        report.receipt_status = dict(sorted(counts.items()))
        report.remaining = len(targets) - counts.get("complete", 0)
        report.excluded_namespaces = sorted(excluded)
        complete = _all_complete(counts, targets) and not excluded
        try:
            store.finish(approval_sha256, owner_token, complete=complete)
        except LeaseLost:
            report.stopped, report.state = report.stopped or "lease_lost", "LEASE_LOST"
            return report
        report.state = "APPLIED" if complete else "INCOMPLETE"
        if complete and report.stopped == "rebuild_budget":
            report.stopped = None  # the budget ran out exactly as the last target finished
        elif not complete and report.stopped is None:
            # Nothing claimable was left: another owner's live receipt leases (a crashed run's
            # lapse within LEASE_SECONDS), or receipts left terminal or failed.
            report.stopped = "receipts_leased" if counts.get("claimed") else "not_rebuilt"
        return report
    except LeaseLost:
        raise
    except BaseException:
        # Anything unexpected (a graph error mid-pass, Ctrl-C): release now, then surface it.
        release_on_error(store, approval_sha256, owner_token)
        raise
