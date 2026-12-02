"""``menhir ingest-apply --stage projections`` scalar View rebuild (ADR 0011 phase 4), offline.

The repair queue, scope reads and rebuilder are in-memory fakes with the contracts of the real
ones (MERGE-on-create receipts keyed by ``scalar_rebuild_repair_key``, operation/namespace-scoped
claims); the run journal is the real SQLite ``IngestApplyRunStore``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from menhir.infrastructure.ingest_apply_runs import (
    IngestApplyRunError,
    IngestApplyRunStore,
    LeaseLost,
)
from menhir.infrastructure.view_projection_repair import (
    ViewProjectionRepairClaim,
    scalar_rebuild_repair_key,
)
from menhir.services import ingest_apply_projections as proj
from menhir.services.ingest_apply import ApplyRefused, _digest
from menhir.services.view_projection_repair import ViewProjectionRepairService

SNAP: dict[str, Any] = {
    "generation": "g-1",
    "dataset_sha256": "d" * 64,
    "database": "neo4j",
    "store_id": "store-1",
    "store_created": "2026-01-01T00:00:00Z",
}
AS_OF = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
HISTORY = proj.fold_settings(counting_enabled=True, count_match=False, scalar_history=True)
STATE_ONLY = proj.fold_settings(counting_enabled=True, count_match=False, scalar_history=False)


class FakeRepairs:
    def __init__(self, subjects: list[tuple[str, str]]) -> None:
        self.subjects = list(subjects)
        self.receipts: dict[str, dict[str, Any]] = {}
        self.produce_calls = 0

    def list_scalar_rebuild_subjects(self, namespaces: list[str]) -> list[dict[str, str]]:
        return [
            {"namespace": ns, "subject_uuid": s}
            for ns, s in sorted(set(self.subjects))
            if ns in namespaces
        ]

    def produce_scalar_rebuild_receipts(
        self, *, operation_id: str, targets: list[dict[str, str]]
    ) -> int:
        self.produce_calls += 1
        created = 0
        for t in targets:
            key = scalar_rebuild_repair_key(operation_id, t)
            if key not in self.receipts:  # MERGE: ON CREATE only
                self.receipts[key] = {"op": operation_id, "target": dict(t), "status": "pending"}
                created += 1
        return created

    def receipt_status_counts(self, operation_id: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for r in self.receipts.values():
            if r["op"] == operation_id:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
        return counts


class FakeScope:
    def __init__(self, namespaces: list[str]) -> None:
        self.erasing: set[str] = set()
        self.in_flight: set[str] = set()
        self.calls = 0
        self.namespaces = namespaces

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        self.calls += 1
        return {
            ns: {"erasing": int(ns in self.erasing), "in_flight": int(ns in self.in_flight)}
            for ns in namespaces
        }


class FakeService:
    """run_pending contract: claim own-operation pending/failed receipts, then transition."""

    def __init__(
        self, repairs: FakeRepairs, fails: Callable[[dict[str, Any]], bool] | None = None
    ) -> None:
        self.repairs = repairs
        self.fails = fails or (lambda receipt: False)
        self.calls: list[dict[str, Any]] = []
        self.after_pass: Callable[[int], None] | None = None

    def run_pending(
        self, *, owner_id: str, limit: int, lease_seconds: int, namespaces: list[str],
        operation_id: str, as_of: datetime,
    ) -> dict[str, Any]:
        eligible = sorted(
            key for key, r in self.repairs.receipts.items()
            if r["op"] == operation_id
            and r["status"] in ("pending", "failed")
            and r["target"]["namespace"] in namespaces
        )[:limit]
        done = failed = 0
        for key in eligible:
            receipt = self.repairs.receipts[key]
            if self.fails(receipt):
                receipt["status"] = "failed"
                failed += 1
            else:
                receipt["status"] = "complete"
                done += 1
        self.calls.append({
            "owner_id": owner_id, "limit": limit, "namespaces": list(namespaces),
            "operation_id": operation_id, "as_of": as_of, "claimed": len(eligible),
        })
        if self.after_pass is not None:
            self.after_pass(len(self.calls))
        return {
            "claimed": len(eligible), "complete": done, "failed": failed,
            "terminal_not_rebuildable": 0, "lost_claim": 0, "results": [],
        }


class Env:
    def __init__(
        self, tmp_path: Path, subjects: list[tuple[str, str]], namespaces: list[str],
        settings: dict | None = None,
    ) -> None:
        self.repairs = FakeRepairs(subjects)
        self.scope = FakeScope(namespaces)
        self.service = FakeService(self.repairs)
        self.store = IngestApplyRunStore(db_path=tmp_path / "journal.db", lease_ttl_s=600.0)
        self.namespaces = namespaces
        self.settings = settings if settings is not None else HISTORY
        self.as_of = AS_OF
        self.snapshot = dict(SNAP)

    def dry(self, **over: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "snapshot": self.snapshot, "namespaces": self.namespaces, "as_of": self.as_of,
            "settings": self.settings,
        }
        args.update(over)
        return proj.dry_run(self.repairs, self.scope, **args)

    def apply(self, sha: str, *, owner: str = "owner-1", max_rebuilds: int = 1000,
              **over: Any) -> proj.ProjectionReport:
        args: dict[str, Any] = {
            "snapshot": self.snapshot, "namespaces": self.namespaces, "as_of": self.as_of,
            "settings": self.settings,
        }
        args.update(over)
        return proj.apply(
            self.repairs, self.scope, self.store, self.service,
            approval_sha256=sha, max_rebuilds=max_rebuilds, owner_token=owner, **args,
        )

    def claimed_total(self) -> int:
        return sum(c["claimed"] for c in self.service.calls)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path, [("a", "s1"), ("a", "s2"), ("b", "s3")], ["a", "b"])


# ------------------------------------------------------------------ pure helpers


def test_pinned_as_of_rejects_naive_and_garbage_and_normalises_to_utc() -> None:
    with pytest.raises(ApplyRefused, match="offset"):
        proj.pinned_as_of("2026-01-01T00:00:00")
    with pytest.raises(ApplyRefused, match="ISO"):
        proj.pinned_as_of("not-a-time")
    parsed = proj.pinned_as_of("2026-01-01T02:00:00+02:00")
    assert parsed == datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    assert parsed.utcoffset() == timedelta(0)
    assert parsed.isoformat() == "2026-01-01T00:00:00+00:00"


def test_kinds_without_history_are_scalar_state_only() -> None:
    assert proj.kinds(STATE_ONLY) == ["scalar_state"]
    assert proj.kinds(HISTORY) == ["scalar_state", "scalar_history"]
    repairs = FakeRepairs([("a", "s1")])
    kinds_seen = {proj.parse_target(t)["kind"] for t in proj.list_targets(repairs, ["a"], STATE_ONLY)}
    assert kinds_seen == {"scalar_state"}
    assert len(proj.list_targets(repairs, ["a"], HISTORY)) == 2


# ------------------------------------------------------------------ dry run


def test_dry_run_writes_nothing_and_sha_is_the_manifest_digest(env: Env) -> None:
    report = env.dry()
    targets = proj.list_targets(env.repairs, env.namespaces, env.settings)
    manifest = proj.build_manifest(
        snapshot=env.snapshot, namespaces=env.namespaces, as_of=env.as_of,
        settings=env.settings, targets=targets,
    )
    assert report["manifest_sha256"] == _digest(manifest)
    assert report["targets"] == 6
    assert report["targets_by_kind"] == {"scalar_history": 3, "scalar_state": 3}
    assert report["targets_by_namespace"] == {"a": 4, "b": 2}
    assert env.repairs.produce_calls == 0 and not env.repairs.receipts
    assert env.service.calls == []
    assert env.store.get(report["manifest_sha256"]) is None


def test_dry_run_sha_changes_with_every_approved_input(env: Env) -> None:
    base = env.dry()["manifest_sha256"]
    variants = {
        "as_of": env.dry(as_of=AS_OF + timedelta(seconds=1)),
        "settings": env.dry(settings=STATE_ONLY),
        "count_match": env.dry(settings=proj.fold_settings(
            counting_enabled=True, count_match=True, scalar_history=True)),
        "namespaces": env.dry(namespaces=["a"]),
        "snapshot": env.dry(snapshot={**SNAP, "store_id": "other"}),
    }
    env.repairs.subjects.append(("a", "s-new"))
    variants["targets"] = env.dry()
    shas = {name: r["manifest_sha256"] for name, r in variants.items()}
    for name, sha in shas.items():
        assert sha != base, name
    assert len(set(shas.values())) == len(shas)


# ------------------------------------------------------------------ refusals


def test_apply_with_wrong_sha_refused_before_any_write(env: Env) -> None:
    with pytest.raises(ApplyRefused, match="differ from the approved"):
        env.apply("0" * 64)
    assert env.repairs.produce_calls == 0 and env.service.calls == []
    assert env.store.get("0" * 64) is None


def test_apply_refused_when_a_new_subject_appears_after_dry_run(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    env.repairs.subjects.append(("b", "s-late"))
    with pytest.raises(ApplyRefused, match="differ from the approved"):
        env.apply(sha)
    assert env.repairs.produce_calls == 0 and not env.repairs.receipts
    assert env.service.calls == []
    assert env.store.get(sha) is None


def test_apply_refuses_negative_budget(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    with pytest.raises(ApplyRefused, match="max-rebuilds"):
        env.apply(sha, max_rebuilds=-1)
    assert env.service.calls == []


@pytest.mark.parametrize("flag", ["erasing", "in_flight"])
def test_apply_refuses_erasing_or_in_flight_namespace_at_start(env: Env, flag: str) -> None:
    sha = env.dry()["manifest_sha256"]
    getattr(env.scope, flag).add("b")
    with pytest.raises(ApplyRefused):
        env.apply(sha)
    assert env.repairs.produce_calls == 0 and env.service.calls == []
    assert env.store.get(sha) is None


# ------------------------------------------------------------------ happy path


def test_apply_rebuilds_every_target_with_operation_id_and_pinned_as_of(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    report = env.apply(sha)
    assert report.state == "APPLIED" and report.stopped is None
    assert report.receipts_created == 6 and report.rebuilds == 6 and report.complete == 6
    assert report.remaining == 0 and report.receipt_status == {"complete": 6}
    assert env.service.calls, "run_pending must be called"
    for call in env.service.calls:
        assert call["operation_id"] == sha
        assert call["as_of"] == AS_OF
        assert call["owner_id"] == "owner-1"
    row = env.store.get(sha)
    assert row is not None and row["state"] == "APPLIED"
    assert row["embed_calls"] == 6 and row["written"] == 6 and row["failed"] == 0


def test_apply_when_already_applied_does_nothing_more(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    env.apply(sha)
    calls = len(env.service.calls)
    again = env.apply(sha, owner="owner-2")
    assert again.state == "APPLIED" and again.rebuilds == 0 and again.remaining == 0
    assert len(env.service.calls) == calls


def test_an_applied_journal_over_a_re_restored_graph_is_refused(env: Env) -> None:
    # Same snapshot identity and SHA, but the receipts are gone (a fresh copy).
    sha = env.dry()["manifest_sha256"]
    assert env.apply(sha).state == "APPLIED"
    env.repairs.receipts.clear()
    calls = len(env.service.calls)
    with pytest.raises(proj.ApplyRefused, match="--journal-db"):
        env.apply(sha, owner="owner-2")
    assert len(env.service.calls) == calls


def test_zero_targets_is_applied_with_zero_rebuilds(tmp_path: Path) -> None:
    env = Env(tmp_path, [], ["a"])
    report = env.dry()
    assert report["targets"] == 0
    result = env.apply(report["manifest_sha256"])
    assert result.state == "APPLIED"
    assert result.rebuilds == 0 and result.receipts_created == 0 and result.remaining == 0


# ------------------------------------------------------------------ budget and resume


def test_budget_stops_incomplete_then_resume_finishes_without_recreating_receipts(
    env: Env,
) -> None:
    sha = env.dry()["manifest_sha256"]
    first = env.apply(sha, max_rebuilds=4)
    assert first.state == "INCOMPLETE" and first.stopped == "rebuild_budget"
    assert first.receipts_created == 6
    assert env.claimed_total() == 4
    assert first.remaining == 2

    second = env.apply(sha, owner="owner-2", max_rebuilds=100)
    assert second.state == "APPLIED"
    assert second.receipts_created == 0
    assert second.rebuilds == 2
    assert env.claimed_total() == 6, "each receipt is rebuilt exactly once across both runs"
    assert second.receipt_status == {"complete": 6}
    row = env.store.get(sha)
    assert row is not None and row["state"] == "APPLIED" and row["embed_calls"] == 6


def test_resume_works_from_journal_targets_even_if_the_live_listing_has_changed(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    env.apply(sha, max_rebuilds=1)
    env.repairs.subjects.append(("a", "s-new"))  # would refuse a first run
    result = env.apply(sha, owner="owner-2")
    assert result.state == "APPLIED"
    assert result.receipt_status == {"complete": 6}


@pytest.mark.parametrize(
    "override",
    [
        {"as_of": AS_OF + timedelta(hours=1)},
        {"settings": STATE_ONLY},
        {"namespaces": ["a"]},
    ],
    ids=["as_of", "settings", "namespaces"],
)
def test_resume_with_different_identity_is_refused_and_claims_nothing(
    env: Env, override: dict[str, Any]
) -> None:
    sha = env.dry()["manifest_sha256"]
    env.apply(sha, max_rebuilds=1)
    calls_before = len(env.service.calls)
    pending_before = dict(env.repairs.receipt_status_counts(sha))
    with pytest.raises(IngestApplyRunError, match="different"):
        env.apply(sha, owner="owner-2", **override)
    assert len(env.service.calls) == calls_before
    assert env.repairs.receipt_status_counts(sha) == pending_before
    # The legitimate owner can still resume with the approved identity.
    assert env.apply(sha, owner="owner-2").state == "APPLIED"


# ------------------------------------------------------------------ failure and erasure


def test_permanently_failing_receipts_stop_the_run_after_max_idle_passes(env: Env) -> None:
    env.service.fails = lambda receipt: True
    sha = env.dry()["manifest_sha256"]
    report = env.apply(sha)
    assert report.state == "INCOMPLETE" and report.stopped == "rebuild_failing"
    assert len(env.service.calls) == proj.MAX_IDLE_PASSES
    assert report.complete == 0 and report.failed == 6 * proj.MAX_IDLE_PASSES
    assert report.receipt_status == {"failed": 6}
    assert report.remaining == 6
    row = env.store.get(sha)
    assert row is not None and row["state"] == "INCOMPLETE"


def test_a_pass_with_progress_resets_the_idle_counter(env: Env) -> None:
    attempts: dict[str, int] = {}

    def flaky(receipt: dict[str, Any]) -> bool:
        key = receipt["target"]["subject_uuid"] + receipt["target"]["kind"]
        attempts[key] = attempts.get(key, 0) + 1
        return attempts[key] < 2  # first attempt of every receipt fails, second succeeds

    env.service.fails = flaky
    sha = env.dry()["manifest_sha256"]
    report = env.apply(sha)
    assert report.state == "APPLIED"
    assert report.failed == 6 and report.complete == 6


def test_erasure_starting_mid_run_excludes_that_namespace(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proj, "PASS_SIZE", 1)
    sha = env.dry()["manifest_sha256"]
    original = env.scope.reembed_scope_state

    def flip(namespaces: list[str]) -> dict[str, dict[str, int]]:
        if env.service.calls:  # after the first pass has run
            env.scope.erasing.add("b")
        return original(namespaces)

    env.scope.reembed_scope_state = flip  # type: ignore[method-assign]
    report = env.apply(sha)
    assert report.state == "INCOMPLETE"
    assert report.excluded_namespaces == ["b"]
    later = env.service.calls[1:]
    assert later, "the run continued for the namespace still live"
    assert all(c["namespaces"] == ["a"] for c in later)
    b_status = {
        r["status"] for r in env.repairs.receipts.values() if r["target"]["namespace"] == "b"
    }
    assert b_status == {"pending"}
    assert report.remaining is not None and report.remaining >= 2


def test_every_namespace_erasing_mid_run_stops_with_erasure(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proj, "PASS_SIZE", 1)
    sha = env.dry()["manifest_sha256"]
    original = env.scope.reembed_scope_state

    def flip(namespaces: list[str]) -> dict[str, dict[str, int]]:
        if env.service.calls:
            env.scope.erasing.update({"a", "b"})
        return original(namespaces)

    env.scope.reembed_scope_state = flip  # type: ignore[method-assign]
    report = env.apply(sha)
    assert report.state == "INCOMPLETE" and report.stopped == "erasure"
    assert len(env.service.calls) == 1


def test_lease_lost_mid_run_stops_without_further_passes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proj, "PASS_SIZE", 1)
    sha = env.dry()["manifest_sha256"]

    def steal(_n: int) -> None:
        conn = sqlite3.connect(env.store.db_path)
        try:
            conn.execute(
                "UPDATE ingest_apply_runs SET owner_token = 'thief' WHERE manifest_sha256 = ?",
                (sha,),
            )
            conn.commit()
        finally:
            conn.close()

    env.service.after_pass = steal
    report = env.apply(sha)
    assert report.state == "LEASE_LOST" and report.stopped == "lease_lost"
    assert len(env.service.calls) == 1
    row = env.store.get(sha)
    assert row is not None and row["state"] == "APPLYING" and row["owner_token"] == "thief"


# ------------------------------------------------------------------ record_batch


def _begun(tmp_path: Path) -> tuple[IngestApplyRunStore, str]:
    store = IngestApplyRunStore(db_path=tmp_path / "rb.db", lease_ttl_s=600.0)
    store.begin(
        manifest_sha256="m" * 64, snapshot_sha256="s" * 64, stage="projections",
        model="scalar-rebuild", targets=["t1"], owner_token="o1",
    )
    return store, "m" * 64


def test_record_batch_adds_counts_and_accumulates(tmp_path: Path) -> None:
    store, sha = _begun(tmp_path)
    store.record_batch(sha, "o1", calls=5, written=3, failed=1, empty=1)
    store.record_batch(sha, "o1", calls=2, written=2, refused=0)
    row = store.get(sha)
    assert row is not None
    assert (row["embed_calls"], row["written"], row["failed"], row["empty"], row["refused"]) == (
        7, 5, 1, 1, 0)


def test_record_batch_rejects_unknown_outcome_and_changes_nothing(tmp_path: Path) -> None:
    store, sha = _begun(tmp_path)
    with pytest.raises(ValueError, match="unknown outcome"):
        store.record_batch(sha, "o1", calls=1, written=1, bogus=1)
    with pytest.raises(ValueError):
        store.record_batch(sha, "o1", calls=1, state="APPLIED")
    row = store.get(sha)
    assert row is not None and row["embed_calls"] == 0 and row["written"] == 0
    assert row["state"] == "APPLYING"


def test_record_batch_by_non_owner_raises_lease_lost_and_changes_nothing(tmp_path: Path) -> None:
    store, sha = _begun(tmp_path)
    with pytest.raises(LeaseLost):
        store.record_batch(sha, "intruder", calls=4, written=4)
    row = store.get(sha)
    assert row is not None and row["embed_calls"] == 0 and row["written"] == 0


# ------------------------------------------------------------------ run_pending forwarding


def _claim(kind: str) -> ViewProjectionRepairClaim:
    return ViewProjectionRepairClaim(
        repair_key=f"op\x1f{kind}\x1fa\x1fs1", owner_id="w", claim_token="t",
        view_uuid="", view_key=f"ingest-apply:{kind}:s1", view_kind=kind, view_subtype="",
        source_family="ingest_apply", namespace="a", namespace_key="a", fence_generation=0,
        subject_uuid="s1", predicate="", domain="", attempt_count=1,
    )


class _Store:
    def __init__(self, claims: list[ViewProjectionRepairClaim]) -> None:
        self.claims = claims
        self.claim_kwargs: list[dict[str, Any]] = []
        self.completed: list[str] = []

    def claim_pending(self, **kwargs: Any) -> list[ViewProjectionRepairClaim]:
        self.claim_kwargs.append(kwargs)
        return list(self.claims)

    def complete(self, claim: ViewProjectionRepairClaim) -> bool:
        self.completed.append(claim.repair_key)
        return True

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool:
        return True

    def terminal_not_rebuildable(self, claim: ViewProjectionRepairClaim, reason: str) -> bool:
        return True


class _OldRebuilder:
    """No ``as_of`` parameter: passing one raises TypeError, which would fail the receipt."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def rebuild_scalar_state(self, subject_uuid, *, namespace=None, source="x"):  # type: ignore[no-untyped-def]
        self.calls.append(("state", subject_uuid))
        return {"complete": True}

    def rebuild_scalar_history(self, subject_uuid, *, namespace=None, source="x"):  # type: ignore[no-untyped-def]
        self.calls.append(("history", subject_uuid))
        return {"complete": True}


class _PinnedRebuilder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def rebuild_scalar_state(self, subject_uuid, *, namespace=None, source="x", as_of=None):  # type: ignore[no-untyped-def]
        self.calls.append(("state", as_of))
        return {"complete": True}

    def rebuild_scalar_history(self, subject_uuid, *, namespace=None, source="x", as_of=None):  # type: ignore[no-untyped-def]
        self.calls.append(("history", as_of))
        return {"complete": True}


def test_run_pending_without_as_of_passes_no_as_of_kwarg() -> None:
    store = _Store([_claim("scalar_state"), _claim("scalar_history")])
    rebuilder = _OldRebuilder()
    summary = ViewProjectionRepairService(store, scalar_rebuilder=rebuilder).run_pending(
        owner_id="w", limit=5
    )
    assert summary["complete"] == 2 and summary["failed"] == 0
    assert rebuilder.calls == [("state", "s1"), ("history", "s1")]


def test_run_pending_with_as_of_reaches_both_scalar_rebuilders() -> None:
    store = _Store([_claim("scalar_state"), _claim("scalar_history")])
    rebuilder = _PinnedRebuilder()
    pinned = datetime(2026, 3, 4, 5, 6, tzinfo=timezone.utc)
    summary = ViewProjectionRepairService(store, scalar_rebuilder=rebuilder).run_pending(
        owner_id="w", limit=5, as_of=pinned
    )
    assert summary["complete"] == 2
    assert rebuilder.calls == [("state", pinned), ("history", pinned)]
    # Unpinned on the same rebuilder: the default (None) is what the rebuilder sees.
    rebuilder.calls.clear()
    ViewProjectionRepairService(store, scalar_rebuilder=rebuilder).run_pending(
        owner_id="w", limit=5
    )
    assert rebuilder.calls == [("state", None), ("history", None)]


def test_run_pending_with_as_of_on_a_rebuilder_that_cannot_take_it_fails_the_receipt() -> None:
    store = _Store([_claim("scalar_state")])
    summary = ViewProjectionRepairService(store, scalar_rebuilder=_OldRebuilder()).run_pending(
        owner_id="w", limit=5, as_of=AS_OF
    )
    assert summary["complete"] == 0 and summary["failed"] == 1


def test_run_pending_forwards_operation_id_and_namespaces_only_when_given() -> None:
    store = _Store([])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_PinnedRebuilder())
    service.run_pending(owner_id="w", limit=3)
    service.run_pending(owner_id="w", limit=3, operation_id="op-1")
    service.run_pending(owner_id="w", limit=3, namespaces=["a"], operation_id="op-2")
    plain, with_op, with_both = store.claim_kwargs
    assert "operation_id" not in plain and "namespaces" not in plain
    assert with_op["operation_id"] == "op-1" and "namespaces" not in with_op
    assert with_both["operation_id"] == "op-2" and with_both["namespaces"] == ["a"]


class _CapturingGraph:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query: str, params: dict | None = None, **_: Any) -> list:
        self.calls.append((query, dict(params or {})))
        return []


def test_an_unscoped_claim_excludes_operation_scoped_receipts() -> None:
    # Review F2: the consolidation scheduler claims with no operation id.
    from menhir.infrastructure.view_projection_repair import (
        OPERATION_SCOPED_KINDS,
        ViewProjectionRepairRepository,
    )

    graph = _CapturingGraph()
    repo = ViewProjectionRepairRepository(graph)
    repo.claim_pending(owner_id="scheduler", namespaces=["a"])
    query, params = graph.calls[-1]
    assert "NOT coalesce(r.operation_kind, '') IN $operation_scoped_kinds" in query
    assert params["operation_scoped_kinds"] == list(OPERATION_SCOPED_KINDS)
    assert "INGEST_APPLY_SCALAR_REBUILD" in OPERATION_SCOPED_KINDS

    repo.claim_pending(owner_id="ingest", namespaces=["a"], operation_id="op")
    query, params = graph.calls[-1]
    assert "operation_scoped_kinds" not in query and params["operation_id"] == "op"


def test_a_resume_under_another_stage_version_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review F5: the projection contract version is bound into the manifest and the resume.
    sha = env.dry()["manifest_sha256"]
    env.apply(sha, max_rebuilds=1)
    calls = len(env.service.calls)
    monkeypatch.setitem(proj.DECLARED_STAGE_VERSIONS, "projections", "999")
    with pytest.raises(IngestApplyRunError, match="different"):
        env.apply(sha, owner="owner-2")
    assert len(env.service.calls) == calls
    assert env.dry()["manifest_sha256"] != sha


def test_an_unexpected_error_mid_pass_releases_the_run(env: Env) -> None:
    # Review F8: a run that errors is left INCOMPLETE and unleased, not APPLYING.
    sha = env.dry()["manifest_sha256"]

    def boom(_n: int) -> None:
        raise RuntimeError("graph went away")

    env.service.after_pass = boom
    with pytest.raises(RuntimeError, match="graph went away"):
        env.apply(sha)
    row = env.store.get(sha)
    assert row is not None and row["state"] == "INCOMPLETE" and row["owner_token"] is None
    env.service.after_pass = None
    assert env.apply(sha, owner="owner-2").state == "APPLIED"


def test_a_resume_refuses_when_the_runs_receipts_are_gone(env: Env) -> None:
    # An erasure purge deletes receipts in its scope; recreating them would rebuild against
    # a graph the approval no longer describes.
    sha = env.dry()["manifest_sha256"]
    assert env.apply(sha, max_rebuilds=1).state == "INCOMPLETE"
    victim = next(iter(env.repairs.receipts))
    del env.repairs.receipts[victim]
    calls = len(env.service.calls)
    with pytest.raises(proj.ApplyRefused, match="gone"):
        env.apply(sha, owner="owner-2")
    assert len(env.service.calls) == calls
    row = env.store.get(sha)
    assert row is not None and row["state"] == "INCOMPLETE" and row["owner_token"] is None


def test_a_crash_before_receipts_were_produced_resumes_normally(env: Env) -> None:
    sha = env.dry()["manifest_sha256"]
    original = env.repairs.produce_scalar_rebuild_receipts

    def crash(**_kw: Any) -> int:
        raise RuntimeError("crashed before producing")

    env.repairs.produce_scalar_rebuild_receipts = crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        env.apply(sha)
    env.repairs.produce_scalar_rebuild_receipts = original  # type: ignore[method-assign]
    assert env.apply(sha, owner="owner-2").state == "APPLIED"


def test_receipts_held_by_another_owner_end_incomplete_with_a_reason(env: Env) -> None:
    # Review F13: the run used to end INCOMPLETE with stopped null.
    sha = env.dry()["manifest_sha256"]
    env.apply(sha, max_rebuilds=1)
    for receipt in env.repairs.receipts.values():
        if receipt["status"] == "pending":
            receipt["status"] = "claimed"  # a crashed owner's lease, still live
    report = env.apply(sha, owner="owner-2")
    assert report.state == "INCOMPLETE" and report.stopped == "receipts_leased"
