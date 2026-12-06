"""Journal semantics for ``menhir ingest-apply`` runs (ADR 0011 phase 4), offline."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import ingest_apply_runs as runs
from menhir.infrastructure.ingest_apply_runs import (
    IngestApplyRunError,
    IngestApplyRunStore,
    LeaseLost,
)

MANIFEST = "m" * 64
SNAPSHOT = "s" * 64


class Clock:
    """A controllable replacement for the module's ``_now``."""

    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(runs, "_now", fake)
    return fake


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> IngestApplyRunStore:
    return IngestApplyRunStore(db_path=tmp_path / "journal.db", lease_ttl_s=60.0)


def _begin(store: IngestApplyRunStore, owner: str, **overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "manifest_sha256": MANIFEST,
        "snapshot_sha256": SNAPSHOT,
        "stage": "embeddings",
        "model": "m-1",
        "targets": ["u-3", "u-1", "u-2"],
        "owner_token": owner,
    }
    args.update(overrides)
    return store.begin(**args)


def test_begin_creates_applying_run_with_sorted_targets(store: IngestApplyRunStore) -> None:
    row = _begin(store, "A")
    assert row["state"] == "APPLYING"
    assert row["owner_token"] == "A"
    assert row["targets"] == ["u-1", "u-2", "u-3"]
    assert (row["embed_calls"], row["written"], row["refused"], row["empty"], row["failed"]) == (
        0, 0, 0, 0, 0,
    )
    again = store.get(MANIFEST)
    assert again is not None and again["targets"] == ["u-1", "u-2", "u-3"]
    assert store.get("0" * 64) is None


def test_resume_only_requires_an_existing_run(store: IngestApplyRunStore) -> None:
    with pytest.raises(IngestApplyRunError, match="no matching run to resume"):
        _begin(store, "A", resume_only=True)
    assert store.get(MANIFEST) is None

    _begin(store, "A")
    store.finish(MANIFEST, "A", complete=False)
    resumed = _begin(store, "B", resume_only=True)
    assert resumed["owner_token"] == "B"
    assert resumed["state"] == "APPLYING"


def test_resume_by_other_owner_refused_until_lease_expires(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    _begin(store, "A")
    clock.advance(59)
    with pytest.raises(IngestApplyRunError):
        _begin(store, "B")
    held = store.get(MANIFEST)
    assert held is not None and held["owner_token"] == "A"

    clock.advance(2)  # now past A's 60 s lease
    claimed = _begin(store, "B")
    assert claimed["owner_token"] == "B"
    assert claimed["state"] == "APPLYING"


def test_same_owner_may_reclaim_its_own_live_lease(store: IngestApplyRunStore) -> None:
    _begin(store, "A")
    assert _begin(store, "A")["owner_token"] == "A"


def test_late_calls_from_expired_owner_raise_and_do_not_touch_new_owner(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    _begin(store, "A")
    store.record_call(MANIFEST, "A")
    clock.advance(120)
    _begin(store, "B")
    store.record_call(MANIFEST, "B")
    before = store.get(MANIFEST)
    assert before is not None and before["embed_calls"] == 2

    with pytest.raises(LeaseLost):
        store.record_call(MANIFEST, "A")
    with pytest.raises(LeaseLost):
        store.record_outcome(MANIFEST, "A", "written")
    with pytest.raises(LeaseLost):
        store.finish(MANIFEST, "A", complete=True)

    after = store.get(MANIFEST)
    assert after is not None
    assert after["embed_calls"] == 2 and after["written"] == 0
    assert after["state"] == "APPLYING" and after["owner_token"] == "B"
    assert after["completed_at"] is None


def test_expired_owner_loses_the_lease_even_before_anyone_claims(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    _begin(store, "A")
    clock.advance(61)
    with pytest.raises(LeaseLost):
        store.record_call(MANIFEST, "A")
    row = store.get(MANIFEST)
    assert row is not None and row["embed_calls"] == 0


def test_record_call_renews_the_lease(store: IngestApplyRunStore, clock: Clock) -> None:
    _begin(store, "A")
    clock.advance(50)
    store.record_call(MANIFEST, "A")
    clock.advance(50)  # 100 s after begin, 50 s after the renewal
    store.record_call(MANIFEST, "A")
    with pytest.raises(IngestApplyRunError):
        _begin(store, "B")


@pytest.mark.parametrize(
    "override", [{"snapshot_sha256": "x" * 64}, {"model": "m-2"}, {"stage": "projections"}]
)
def test_begin_with_different_identity_is_refused_and_row_unchanged(
    store: IngestApplyRunStore, clock: Clock, override: dict[str, Any]
) -> None:
    _begin(store, "A")
    store.record_call(MANIFEST, "A")
    clock.advance(500)  # the lease is free, so only the identity check can refuse
    before = store.get(MANIFEST)
    with pytest.raises(IngestApplyRunError):
        _begin(store, "B", **override)
    assert store.get(MANIFEST) == before


def test_begin_on_applied_run_returns_applied_without_changes(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    _begin(store, "A")
    store.record_call(MANIFEST, "A")
    store.record_outcome(MANIFEST, "A", "written")
    store.finish(MANIFEST, "A", complete=True)
    clock.advance(1000)
    before = store.get(MANIFEST)
    assert before is not None and before["state"] == "APPLIED"
    assert before["completed_at"] is not None

    row = _begin(store, "B")
    assert row["state"] == "APPLIED"
    assert row == before
    assert store.get(MANIFEST) == before


@pytest.mark.parametrize("outcome", ["bogus", "embed_calls", "state = 'APPLIED'", ""])
def test_record_outcome_rejects_unknown_outcome(
    store: IngestApplyRunStore, outcome: str
) -> None:
    _begin(store, "A")
    before = store.get(MANIFEST)
    with pytest.raises(ValueError):
        store.record_outcome(MANIFEST, "A", outcome)
    assert store.get(MANIFEST) == before


def test_each_outcome_increments_only_its_own_counter(store: IngestApplyRunStore) -> None:
    _begin(store, "A")
    for outcome in ("written", "written", "refused", "empty", "failed", "failed", "failed"):
        store.record_outcome(MANIFEST, "A", outcome)
    row = store.get(MANIFEST)
    assert row is not None
    assert (row["written"], row["refused"], row["empty"], row["failed"]) == (2, 1, 1, 3)
    assert row["embed_calls"] == 0


def test_incomplete_finish_releases_the_lease_and_a_later_begin_resumes(
    store: IngestApplyRunStore,
) -> None:
    _begin(store, "A")
    store.record_call(MANIFEST, "A")
    store.record_outcome(MANIFEST, "A", "written")
    store.finish(MANIFEST, "A", complete=False)
    row = store.get(MANIFEST)
    assert row is not None
    assert row["state"] == "INCOMPLETE"
    assert row["owner_token"] is None and row["lease_expires_at"] is None
    assert row["completed_at"] is None
    with pytest.raises(LeaseLost):  # a finished run takes no further updates
        store.record_call(MANIFEST, "A")

    resumed = _begin(store, "B")  # no clock advance: finish released the lease
    assert resumed["state"] == "APPLYING"
    assert resumed["owner_token"] == "B"
    assert resumed["embed_calls"] == 1 and resumed["written"] == 1
    assert resumed["targets"] == ["u-1", "u-2", "u-3"]
    store.record_call(MANIFEST, "B")
    final = store.get(MANIFEST)
    assert final is not None and final["embed_calls"] == 2


# --- review F6 and the receipts marker -------------------------------------------------------


def test_heartbeat_renews_the_lease_and_counts_nothing(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    _begin(store, "A")
    clock.advance(50)
    store.heartbeat(MANIFEST, "A")
    clock.advance(50)  # alive only because of the heartbeat
    store.heartbeat(MANIFEST, "A")
    row = store.get(MANIFEST)
    assert row is not None and row["embed_calls"] == 0 and row["owner_token"] == "A"


def test_heartbeat_after_the_lease_lapsed_raises(store: IngestApplyRunStore, clock: Clock) -> None:
    _begin(store, "A")
    clock.advance(61)
    with pytest.raises(LeaseLost):
        store.heartbeat(MANIFEST, "A")


def test_receipts_marker_is_recorded_and_survives_a_resume(
    store: IngestApplyRunStore, clock: Clock
) -> None:
    assert _begin(store, "A")["receipts_produced"] == 0
    store.mark_receipts_produced(MANIFEST, "A")
    store.finish(MANIFEST, "A", complete=False)
    assert _begin(store, "B")["receipts_produced"] == 1


def test_a_journal_made_before_the_marker_column_gains_it(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE ingest_apply_runs (manifest_sha256 TEXT PRIMARY KEY, "
            "snapshot_sha256 TEXT NOT NULL, stage TEXT NOT NULL, model TEXT NOT NULL, "
            "targets_json TEXT NOT NULL, state TEXT NOT NULL, owner_token TEXT, "
            "lease_expires_at TEXT, embed_calls INTEGER NOT NULL DEFAULT 0, "
            "written INTEGER NOT NULL DEFAULT 0, refused INTEGER NOT NULL DEFAULT 0, "
            "empty INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT)"
        )
    store = IngestApplyRunStore(db_path=path)
    row = _begin(store, "A")
    assert row["receipts_produced"] == 0
