"""Counterexample tests for the notice promotion protocol (contract C3).

A fake idempotent ingest (a dict keyed by ``(namespace, idempotency_key)`` that returns the
same episode uuid on replay, exactly like the real ingest idempotency contract) runs against
the real SQLite ``noticing_notices`` table. Offline only.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import Notice
from menhir.infrastructure.telemetry.noticing_store import (
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.services.noticing_promotion import (
    DEPLOYMENT_EXPERIENCE_NAMESPACE,
    _finish_notice,
    _load_candidates,
    _outcome_from_result,
    _prepare_notice,
    promote_open_notices,
)

T0 = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
SRC = ("ci",)
DET = ("shift",)


class FakeIngest:
    """Idempotent ingest: same (namespace, key) always yields the same episode uuid."""

    def __init__(self) -> None:
        self.episodes: dict[tuple[str, str], str] = {}
        self.calls: list[dict[str, Any]] = []
        self.raise_once_after_create = 0
        self.replay_state: str | None = None
        self.hook: Any = None

    def __call__(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(kw)
        key = (kw["namespace"], kw["idempotency_key"])
        replay = key in self.episodes
        if not replay:
            self.episodes[key] = f"00000000-0000-4000-8000-{len(self.episodes) + 1:012d}"
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        if self.raise_once_after_create > 0:
            self.raise_once_after_create -= 1
            raise RuntimeError("connection dropped after the episode was created")
        result: dict[str, Any] = {
            "status": "idempotent_replay" if replay else "queued",
            "episode_id": self.episodes[key],
        }
        if self.replay_state is not None:
            result["processing_state"] = self.replay_state
        return result


def _notice(
    notice_id: str,
    kind: str = "shift_up",
    *,
    subject: str = "ci/ctharvey_menhir/ci/pytest",
    namespace: str = "_deployment",
    onset: datetime = T0,
    noticed: datetime | None = None,
    evidence: list[tuple[str, str]] | None = None,
) -> Notice:
    return Notice(
        notice_id=notice_id,
        kind=kind,
        subject=subject,
        signal="duration_ms",
        namespace=namespace,
        detector="shift",
        onset_at=onset,
        noticed_at=noticed or onset,
        observed={"median": 15000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=evidence or [("ci_runs", f"{notice_id}:1")],
    )


def _db(tmp_path: Path, notices: list[Notice]) -> Path:
    db = tmp_path / "promo.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(conn, baselines=[], states=[], notices=notices)
    return db


def _row(db: Path, notice_id: str) -> dict[str, Any]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM noticing_notices WHERE notice_id = ?", (notice_id,)).fetchone()
    return dict(r)


def _promote(db: Path, ingest: Any, lookup: Any = None) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return promote_open_notices(
            conn,
            ingest_fn=ingest,
            allowed_sources=SRC,
            allowed_detectors=DET,
            episode_namespace_lookup=lookup,
            now=T0 + timedelta(days=1),
        )


# (a) crash between OPEN->PROMOTING and PROMOTED -------------------------------------------


def test_crash_after_episode_created_leaves_promoting_then_rerun_promotes_one_episode(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path, [_notice("a1a1a1a1a1a1a1a1")])
    ingest = FakeIngest()
    ingest.raise_once_after_create = 1

    first = _promote(db, ingest)
    row = _row(db, "a1a1a1a1a1a1a1a1")
    assert row["state"] == "PROMOTING"
    assert row["promotion_namespace"] == DEPLOYMENT_EXPERIENCE_NAMESPACE
    assert len(ingest.episodes) == 1  # the episode exists already, but the notice does not know
    assert first["promoted"] == 0

    second = _promote(db, ingest)
    row = _row(db, "a1a1a1a1a1a1a1a1")
    assert row["state"] == "PROMOTED"
    assert second["promoted"] == 1
    assert len(ingest.episodes) == 1  # idempotency key: the retry did not create a second one
    assert row["promoted_episode_uuid"] == next(iter(ingest.episodes.values()))

    third = _promote(db, ingest)
    assert third == {"promoted": 0, "skipped": 0, "failed": 0}
    assert len(ingest.calls) == 2


# (b) two interleaved promoters -------------------------------------------------------------


def test_reentrant_second_promoter_yields_one_episode_and_final_promoted(tmp_path: Path) -> None:
    db = _db(tmp_path, [_notice("b1b1b1b1b1b1b1b1")])
    ingest = FakeIngest()
    inner_results: list[dict[str, int]] = []

    # While the outer promoter is inside its ingest call (state PROMOTING), a second promoter
    # on another connection runs the whole public API to completion.
    ingest.hook = lambda: inner_results.append(_promote(db, ingest))

    outer = _promote(db, ingest)
    row = _row(db, "b1b1b1b1b1b1b1b1")
    assert row["state"] == "PROMOTED"  # the outer CAS must not drag it back to PROMOTING
    assert len(ingest.episodes) == 1
    assert inner_results == [{"promoted": 1, "skipped": 0, "failed": 0}]
    assert outer["promoted"] == 0  # lost the PROMOTING->PROMOTED compare-and-set
    assert row["promoted_episode_uuid"] == next(iter(ingest.episodes.values()))


def test_stale_candidate_snapshots_never_regress_or_duplicate(tmp_path: Path) -> None:
    db = _db(tmp_path, [_notice("b2b2b2b2b2b2b2b2")])
    ingest = FakeIngest()
    src, det = {"ci"}, {"shift"}
    now = T0 + timedelta(days=1)

    conn_a = sqlite3.connect(db)
    conn_b = sqlite3.connect(db)
    try:
        stale_open = _load_candidates(conn_a)[0]
        also_open = _load_candidates(conn_b)[0]
        assert stale_open["state"] == also_open["state"] == "OPEN"

        plan_a = _prepare_notice(conn_a, stale_open, src_allow=src, det_allow=det)
        assert plan_a["action"] == "ingest"
        # B holds an OPEN snapshot taken before A's CAS: it must lose the race, not re-open.
        plan_b = _prepare_notice(conn_b, also_open, src_allow=src, det_allow=det)
        assert plan_b["action"] == "noop"
        assert _row(db, "b2b2b2b2b2b2b2b2")["state"] == "PROMOTING"

        # B reloads (now sees PROMOTING) and finishes first.
        promoting = _load_candidates(conn_b)[0]
        assert promoting["state"] == "PROMOTING"
        plan_b2 = _prepare_notice(conn_b, promoting, src_allow=src, det_allow=det)
        assert plan_b2["action"] == "ingest"
        assert plan_b2["namespace"] == plan_a["namespace"]
        res_b = ingest(namespace=plan_b2["namespace"], idempotency_key="notice:b2b2b2b2b2b2b2b2")
        assert _finish_notice(conn_b, "b2b2b2b2b2b2b2b2", _outcome_from_result(res_b), now) == "promoted"

        # A finishes later with the same (replayed) episode: a no-op, state stays PROMOTED.
        res_a = ingest(namespace=plan_a["namespace"], idempotency_key="notice:b2b2b2b2b2b2b2b2")
        assert _finish_notice(conn_a, "b2b2b2b2b2b2b2b2", _outcome_from_result(res_a), now) == "noop"

        # A stale PROMOTING snapshot used after completion must not flip the state back.
        late = _prepare_notice(conn_a, promoting, src_allow=src, det_allow=det)
        assert late["action"] == "ingest"  # harmless replay, no state write
        assert _row(db, "b2b2b2b2b2b2b2b2")["state"] == "PROMOTED"
        stale_open_again = _prepare_notice(conn_a, stale_open, src_allow=src, det_allow=det)
        assert stale_open_again["action"] == "noop"
        assert _row(db, "b2b2b2b2b2b2b2b2")["state"] == "PROMOTED"
    finally:
        conn_a.close()
        conn_b.close()
    assert len(ingest.episodes) == 1


# (c) the stored namespace wins over a changed lookup ---------------------------------------


def test_retry_uses_stored_promotion_namespace_when_lookup_changes(tmp_path: Path) -> None:
    db = _db(tmp_path, [_notice("c1c1c1c1c1c1c1c1", evidence=[("ci_runs", "r1"), ("ci_runs", "r2")])])
    ingest = FakeIngest()
    ingest.raise_once_after_create = 1

    _promote(db, ingest, lookup=lambda table, key: "ns_a")
    assert _row(db, "c1c1c1c1c1c1c1c1")["promotion_namespace"] == "ns_a"
    assert _row(db, "c1c1c1c1c1c1c1c1")["state"] == "PROMOTING"

    # The evidence now resolves elsewhere (and a fresh resolution would also differ).
    _promote(db, ingest, lookup=lambda table, key: "ns_b")
    assert [c["namespace"] for c in ingest.calls] == ["ns_a", "ns_a"]
    assert len(ingest.episodes) == 1
    row = _row(db, "c1c1c1c1c1c1c1c1")
    assert row["state"] == "PROMOTED"
    assert row["promotion_namespace"] == "ns_a"


# (d) replayed failed episode ---------------------------------------------------------------


def test_replay_of_failed_episode_is_terminal_failed_and_not_retried(tmp_path: Path) -> None:
    db = _db(tmp_path, [_notice("d1d1d1d1d1d1d1d1")])
    ingest = FakeIngest()
    ingest.replay_state = "failed"

    res = _promote(db, ingest)
    row = _row(db, "d1d1d1d1d1d1d1d1")
    assert res["failed"] == 1
    assert row["state"] == "FAILED"
    assert row["promotion_error_code"] == "replay_failed"
    assert row["promoted_episode_uuid"] is None

    ingest.replay_state = None
    again = _promote(db, ingest)
    assert again == {"promoted": 0, "skipped": 0, "failed": 0}
    assert len(ingest.calls) == 1
    assert _row(db, "d1d1d1d1d1d1d1d1")["state"] == "FAILED"


# (e) follow-ups of failed / promoted parents -----------------------------------------------


def test_cleared_followup_of_failed_parent_is_failed_parent_failed(tmp_path: Path) -> None:
    parent = _notice("e1e1e1e1e1e1e1e1", "shift_up", noticed=T0)
    cleared = _notice("e2e2e2e2e2e2e2e2", "cleared", noticed=T0 + timedelta(hours=2))
    db = _db(tmp_path, [parent, cleared])
    ingest = FakeIngest()
    ingest.replay_state = "failed"

    _promote(db, ingest)
    assert _row(db, "e1e1e1e1e1e1e1e1")["state"] == "FAILED"
    follow = _row(db, "e2e2e2e2e2e2e2e2")
    assert follow["state"] == "FAILED"
    assert follow["promotion_error_code"] == "parent_failed"
    assert len(ingest.calls) == 1  # the follow-up never reached ingest


def test_cleared_followup_of_promoted_parent_goes_to_parents_namespace(tmp_path: Path) -> None:
    parent = _notice("e3e3e3e3e3e3e3e3", "shift_up", noticed=T0, evidence=[("ci_runs", "p1")])
    cleared = _notice(
        "e4e4e4e4e4e4e4e4", "cleared", noticed=T0 + timedelta(hours=2), evidence=[("ci_runs", "c1")]
    )
    db = _db(tmp_path, [parent, cleared])
    ingest = FakeIngest()
    where = {"p1": "ns_parent", "c1": "ns_other"}

    res = _promote(db, ingest, lookup=lambda table, key: where.get(key))
    assert res["promoted"] == 2
    by_key = {c["idempotency_key"]: c["namespace"] for c in ingest.calls}
    assert by_key["notice:e3e3e3e3e3e3e3e3"] == "ns_parent"
    assert by_key["notice:e4e4e4e4e4e4e4e4"] == "ns_parent"  # not ns_other, its own evidence
    assert _row(db, "e4e4e4e4e4e4e4e4")["promotion_namespace"] == "ns_parent"


# (f) render failure ------------------------------------------------------------------------


def test_render_failure_is_failed_render_failed_and_does_not_block_next_notice(
    tmp_path: Path,
) -> None:
    bad_evidence = _notice("f1f1f1f1f1f1f1f1", subject="ci/r/ci/one", noticed=T0)
    bad_observed = _notice("f2f2f2f2f2f2f2f2", subject="ci/r/ci/two", noticed=T0 + timedelta(minutes=1))
    good = _notice("f3f3f3f3f3f3f3f3", subject="ci/r/ci/three", noticed=T0 + timedelta(minutes=2))
    db = _db(tmp_path, [bad_evidence, bad_observed, good])
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE noticing_notices SET evidence_json = ? WHERE notice_id = ?",
            ("{not json", "f1f1f1f1f1f1f1f1"),
        )
        conn.execute(
            "UPDATE noticing_notices SET observed_json = ? WHERE notice_id = ?",
            ("[[[", "f2f2f2f2f2f2f2f2"),
        )
        conn.commit()
    ingest = FakeIngest()

    res = _promote(db, ingest, lookup=lambda table, key: None)
    for nid in ("f1f1f1f1f1f1f1f1", "f2f2f2f2f2f2f2f2"):
        row = _row(db, nid)
        assert row["state"] == "FAILED", nid
        assert row["promotion_error_code"] == "render_failed"
    assert _row(db, "f3f3f3f3f3f3f3f3")["state"] == "PROMOTED"
    assert res["failed"] == 2 and res["promoted"] == 1
    assert [c["idempotency_key"] for c in ingest.calls] == ["notice:f3f3f3f3f3f3f3f3"]


# (g) tenant isolation ----------------------------------------------------------------------


def test_namespace_resolution_never_crosses_tenants(tmp_path: Path) -> None:
    notices = [
        _notice("01" * 8, subject="ci/r/ci/tenant", namespace="tenant_1", evidence=[("ci_runs", "t1")]),
        _notice("02" * 8, subject="ci/r/ci/same", evidence=[("ci_runs", "s1"), ("ci_runs", "s2")]),
        _notice("03" * 8, subject="ci/r/ci/split", evidence=[("ci_runs", "x1"), ("ci_runs", "y1")]),
        _notice("04" * 8, subject="ci/r/ci/partial", evidence=[("ci_runs", "s1"), ("ci_runs", "gone")]),
        _notice("05" * 8, subject="ci/r/ci/one", evidence=[("ci_runs", "s1")]),
    ]
    db = _db(tmp_path, notices)
    ingest = FakeIngest()
    where = {"t1": "tenant_9", "s1": "ns_a", "s2": "ns_a", "x1": "ns_a", "y1": "ns_b"}

    res = _promote(db, ingest, lookup=lambda table, key: where.get(key))
    assert res["promoted"] == 5
    ns_of = {c["idempotency_key"]: c["namespace"] for c in ingest.calls}
    # A tenant-pinned notice keeps its own raw namespace; it never lands in the shared space
    # and the lookup (which would say tenant_9) is not consulted for it.
    assert ns_of["notice:" + "01" * 8] == "tenant_1"
    assert ns_of["notice:" + "01" * 8] != DEPLOYMENT_EXPERIENCE_NAMESPACE
    # A deployment-wide notice only leaves agent-experience when ALL evidence agrees.
    assert ns_of["notice:" + "02" * 8] == "ns_a"
    assert ns_of["notice:" + "03" * 8] == DEPLOYMENT_EXPERIENCE_NAMESPACE  # split
    assert ns_of["notice:" + "04" * 8] == DEPLOYMENT_EXPERIENCE_NAMESPACE  # partially unresolved
    assert ns_of["notice:" + "05" * 8] == "ns_a"
    assert all(c["store_only"] is True for c in ingest.calls)

    # No lookup at all: everything deployment-wide falls back to agent-experience.
    ingest2 = FakeIngest()
    db3 = tmp_path / "second.db"
    with contextlib.closing(sqlite3.connect(db3)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn, baselines=[], states=[], notices=[_notice("06" * 8, subject="ci/r/ci/nolookup")]
        )
    _promote(db3, ingest2, lookup=None)
    assert [c["namespace"] for c in ingest2.calls] == [DEPLOYMENT_EXPERIENCE_NAMESPACE]
