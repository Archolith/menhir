"""Round-2 counterexample tests for the noticing remediation (N1, N1b, N2-N5, N7-N9, N11, N17).

Each test replays a concrete dangerous scenario (a rebuild clock that keeps moving over the same
data, a rejected ingest that would pin a notice in PROMOTING forever, a lease lost during
promotion, a stored ``built_at`` from a fast clock, ...) against the real SQLite tables and the
real engine. Offline only: sqlite temp files, fakes, no Neo4j, no LLM, no network.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from menhir.api import route_tools
from menhir.domain.ingest import IdempotencyKeyConflict
from menhir.domain.noticing import Notice
from menhir.domain.secret_scrub import SecretRefused
from menhir.infrastructure.neo4j import SagaOwnershipRevoked
from menhir.infrastructure.telemetry.noticing_store import (
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp import contracts
from menhir.services import noticing_promotion
from menhir.services.noticing_detectors import (
    ADAPT_AFTER_OBS,
    Candidate,
    HabituationState,
)
from menhir.services.noticing_promotion import (
    promote_open_notices,
    promote_open_notices_async,
)
from menhir.services.noticing_service import rebuild_noticing_sync
from menhir.services.scheduler_tasks import rebuild_noticing

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _new_db(tmp_path: Path, name: str = "telemetry.db") -> Path:
    db = tmp_path / name
    McpTelemetryStore(db_path=db)._ensure_ready()
    return db


def _insert_mcp(
    conn: sqlite3.Connection,
    ns: str,
    ts: datetime,
    *,
    op: str,
    dur: int,
    success: int = 1,
) -> None:
    conn.execute(
        """
        INSERT INTO mcp_events (
            started_at, completed_at, duration_ms, operation, kind, success, namespace
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts.isoformat(),
            (ts + timedelta(milliseconds=dur)).isoformat(),
            dur,
            op,
            "tool",
            success,
            ns,
        ),
    )


def _fill_two_streams(
    db: Path,
    *,
    ns: str,
    op_a: str,
    op_b: str,
    start: datetime,
    end: datetime,
    a_value: Any,
) -> None:
    """``op_b`` is a steady heartbeat every 10 min (keeps the deployment 'active').

    ``op_a`` emits every 10 min with duration ``a_value(t)`` (an int), or nothing when it is None.
    """
    with contextlib.closing(sqlite3.connect(db)) as conn:
        t = start
        while t <= end:
            dur = a_value(t)
            if dur is not None:
                _insert_mcp(conn, ns, t, op=op_a, dur=dur)
            _insert_mcp(conn, ns, t + timedelta(minutes=1), op=op_b, dur=50)
            t += timedelta(minutes=10)
        conn.commit()


def _notices(db: Path, where: str = "", params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"SELECT * FROM noticing_notices {where} ORDER BY noticed_at, notice_id", params
        ).fetchall()


# ---------------------------------------------------------------------------
# N1. `stopped` caught by finish() and again by the next rebuild's hourly step
# ---------------------------------------------------------------------------


def test_n1_stopped_alarm_has_one_id_across_finish_and_next_rebuild_hourly_step(
    tmp_path: Path,
) -> None:
    """Pre-fix: onset was the check time (finish at the rebuild clock vs the next rebuild's hourly
    step), so the second rebuild minted a second notice id and a second `stopped` row."""
    db = _new_db(tmp_path)
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    stop_a = datetime(2026, 11, 9, 10, 0, tzinfo=UTC)
    end = datetime(2026, 11, 9, 15, 20, tzinfo=UTC)
    _fill_two_streams(
        db,
        ns="proj",
        op_a="tool_a",
        op_b="tool_b",
        start=start,
        end=end,
        a_value=lambda t: 50 if t <= stop_a else None,
    )

    first = rebuild_noticing_sync(
        db, ci_log=None, test_log=None, now=datetime(2026, 11, 9, 14, 50, tzinfo=UTC)
    )
    after_first = _notices(db, "WHERE kind = 'stopped'")
    assert len(after_first) == 1, "the fixture must raise `stopped` via finish() in rebuild 1"
    assert first["notices_inserted"] >= 1

    # Later clock; tool_b kept producing rows in between (later activity in another stream).
    second = rebuild_noticing_sync(
        db, ci_log=None, test_log=None, now=datetime(2026, 11, 9, 15, 10, tzinfo=UTC)
    )
    after_second = _notices(db, "WHERE kind = 'stopped'")

    assert second["notices_inserted"] == 0
    assert len(after_second) == 1
    assert after_second[0]["notice_id"] == after_first[0]["notice_id"]
    # The onset is the first silent active hour, not either rebuild's clock.
    assert after_second[0]["onset_at"] == after_first[0]["onset_at"]
    assert after_second[0]["onset_at"].startswith("2026-11-09T11:00:00")


# ---------------------------------------------------------------------------
# N1b. escalation / adaptation ids are keyed by the episode onset, not the check time
# ---------------------------------------------------------------------------

_T = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
_KEY = "proj|tool/x|duration_ms|shift|shift_up"


def _cand(magnitude: float) -> Candidate:
    return Candidate(
        kind="shift_up",
        detector="shift",
        alert_key="shift_up",
        magnitude=magnitude,
        observed={"median": 900.0},
        expected={"median": 50.0},
        onset_at=_T,
        evidence=[("mcp_events", "1")],
    )


def _drive(state: HabituationState, magnitude: float, now: datetime) -> list[Notice]:
    return state.process_candidate(
        key=_KEY,
        namespace="proj",
        subject="tool/x",
        signal="duration_ms",
        candidate=_cand(magnitude),
        now=now,
        after_event=None,
    )


def _adapt_run(final_call_at: datetime) -> Notice:
    state = HabituationState()
    # ADAPT_AFTER_OBS candidates in the first hour; the last one is the adapting call.
    for i in range(ADAPT_AFTER_OBS - 1):
        _drive(state, 1.0, _T + timedelta(minutes=i))
    out = _drive(state, 1.0, final_call_at)
    adapted = [n for n in out if n.kind == "adapted"]
    assert len(adapted) == 1, "the sequence must reach ADAPTED on the last call"
    return adapted[0]


def test_n1b_adapted_notice_id_independent_of_the_adapting_calls_clock() -> None:
    """Pre-fix the adapted id was keyed by the check time of the adapting call."""
    a = _adapt_run(_T + timedelta(minutes=49))
    b = _adapt_run(_T + timedelta(hours=1, minutes=5))  # same sequence, later adapting call
    assert a.noticed_at != b.noticed_at
    assert a.notice_id == b.notice_id
    assert a.onset_at == b.onset_at == _T


def test_n1b_escalation_notice_id_independent_of_the_escalating_calls_clock() -> None:
    def run(escalate_at: datetime) -> Notice:
        state = HabituationState()
        _drive(state, 1.0, _T)
        out = _drive(state, 5.0, escalate_at)  # >= 2x the alerted magnitude
        assert [n.kind for n in out] == ["shift_up"]
        return out[0]

    a = run(_T + timedelta(minutes=10))
    b = run(_T + timedelta(hours=1, minutes=3))
    assert a.noticed_at != b.noticed_at
    assert a.notice_id == b.notice_id
    assert a.onset_at == b.onset_at == _T


# ---------------------------------------------------------------------------
# N2. one `cleared` per episode, whatever clock each rebuild stops at
# ---------------------------------------------------------------------------


def test_n2_cleared_in_a_quiet_gap_is_emitted_once_across_rebuilds_when_stream_resumes(
    tmp_path: Path,
) -> None:
    """Pre-fix: a rebuild ending in the quiet gap flushed `cleared` at one stamp and the resumed
    stream's step-time clear emitted a second `cleared` at a different stamp. Clears now need
    observed normal windows, so the gap clears nothing and the resumed stream clears once."""
    db = _new_db(tmp_path)
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    slow_from = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
    idle_from = datetime(2026, 11, 9, 10, 0, tzinfo=UTC)
    resume_at = datetime(2026, 11, 9, 20, 0, tzinfo=UTC)
    end = datetime(2026, 11, 10, 4, 0, tzinfo=UTC)

    def a_value(t: datetime) -> int | None:
        if t < slow_from:
            return 50 + (t.minute % 7)
        if t < idle_from:
            return 900 + (t.minute % 7)
        if t >= resume_at:
            return 50 + (t.minute % 7)
        return None  # quiet gap: tool_a silent, tool_b keeps the deployment active

    _fill_two_streams(
        db, ns="proj", op_a="tool_a", op_b="tool_b", start=start, end=end, a_value=a_value
    )

    base = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
    clears_after: list[int] = []
    for hh, mm in ((9, 30), (16, 30), (20, 30), (23, 30), (26, 30), (28, 30)):
        rebuild_noticing_sync(
            db, ci_log=None, test_log=None, now=base + timedelta(hours=hh, minutes=mm)
        )
        clears_after.append(
            len(
                _notices(
                    db,
                    "WHERE subject = 'tool/tool_a' AND signal = 'duration_ms' AND kind = 'cleared'",
                )
            )
        )

    alarms = _notices(
        db, "WHERE subject = 'tool/tool_a' AND signal = 'duration_ms' AND kind = 'shift_up'"
    )
    assert alarms, "the fixture must raise a shift alarm to clear"
    assert clears_after[:3] == [0, 0, 0], f"a silent gap is not recovery: {clears_after}"
    # Exactly one clear once the resumed stream has enough normal windows, and it stays one.
    assert max(clears_after) == 1 and clears_after[-2:] == [1, 1], f"cleared per rebuild: {clears_after}"

    with contextlib.closing(sqlite3.connect(db)) as conn:
        states = conn.execute(
            "SELECT state FROM noticing_state WHERE key LIKE '%tool/tool_a|duration_ms|shift|shift_up'"
        ).fetchall()
    assert states and all(s[0] == "NORMAL" for s in states), "the cleared alarm must not resurrect"


# ---------------------------------------------------------------------------
# N3 / N4. promotion outcomes
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
_SRC = ("ci",)
_DET = ("shift",)


def _notice(
    notice_id: str,
    kind: str = "shift_up",
    *,
    noticed: datetime | None = None,
) -> Notice:
    return Notice(
        notice_id=notice_id,
        kind=kind,
        subject="ci/ctharvey_menhir/ci/pytest",
        signal="duration_ms",
        namespace="_deployment",
        detector="shift",
        onset_at=_T0,
        noticed_at=noticed or _T0,
        observed={"median": 15000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", f"{notice_id}:1")],
    )


def _promo_db(tmp_path: Path, notices: list[Notice]) -> Path:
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


def _promote(db: Path, ingest: Any, **kw: Any) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return promote_open_notices(
            conn,
            ingest_fn=ingest,
            allowed_sources=_SRC,
            allowed_detectors=_DET,
            now=_T0 + timedelta(days=1),
            **kw,
        )


def _raiser(exc: BaseException) -> Any:
    def _ingest(**_kw: Any) -> Any:
        raise exc

    return _ingest


@pytest.mark.parametrize(
    "ingest,state,code",
    [
        (lambda **kw: {"status": "failed"}, "PROMOTING", None),
        (_raiser(SecretRefused(("api_key",))), "FAILED", "secret_refused"),
        (_raiser(ValueError("bad payload")), "FAILED", "ingest_invalid"),
        (_raiser(IdempotencyKeyConflict("different content")), "FAILED", "idempotency_conflict"),
        (_raiser(ConnectionError("reset")), "PROMOTING", None),
    ],
    ids=["rejected", "secret_refused", "value_error", "idempotency_conflict", "transient"],
)
def test_n3_ingest_outcomes_are_terminal_or_retryable_as_specified(
    tmp_path: Path, ingest: Any, state: str, code: str | None
) -> None:
    """Pre-fix ValueError / SecretRefused left the notice PROMOTING forever. A failed status is
    retried: the in-process intake returns it for transient errors too (bounded, see below)."""
    db = _promo_db(tmp_path, [_notice("a1a1a1a1a1a1a1a1")])
    res = _promote(db, ingest)
    row = _row(db, "a1a1a1a1a1a1a1a1")
    assert row["state"] == state
    assert row["promotion_error_code"] == code
    assert row["promoted_episode_uuid"] is None
    if state == "FAILED":
        assert res["failed"] == 1
        # Terminal: a later pass never re-offers it to ingest.
        calls: list[Any] = []
        _promote(db, lambda **kw: calls.append(kw) or {"status": "queued"})
        assert calls == []
    else:
        assert res["promoted"] == 0


def test_n3_failed_status_is_retried_then_exhausted_and_followup_fails_with_parent(
    tmp_path: Path,
) -> None:
    """A repeatedly failed ingest must not hold the parent (and its follow-up) in PROMOTING forever."""
    parent = _notice("b1b1b1b1b1b1b1b1", "shift_up", noticed=_T0)
    cleared = _notice("b2b2b2b2b2b2b2b2", "cleared", noticed=_T0 + timedelta(hours=2))
    db = _promo_db(tmp_path, [parent, cleared])
    calls: list[dict[str, Any]] = []

    def failing(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"status": "failed"}

    for attempt in range(1, noticing_promotion.MAX_PROMOTION_ATTEMPTS):
        _promote(db, failing)
        assert _row(db, "b1b1b1b1b1b1b1b1")["state"] == "PROMOTING", attempt
        assert _row(db, "b2b2b2b2b2b2b2b2")["state"] == "OPEN", attempt  # deferred behind the parent
    _promote(db, failing)
    assert len(calls) == noticing_promotion.MAX_PROMOTION_ATTEMPTS
    row = _row(db, "b1b1b1b1b1b1b1b1")
    assert row["state"] == "FAILED" and row["promotion_error_code"] == "retry_exhausted"

    # Next pass: the follow-up fails with its parent and never reaches ingest.
    _promote(db, failing)
    follow = _row(db, "b2b2b2b2b2b2b2b2")
    assert follow["state"] == "FAILED" and follow["promotion_error_code"] == "parent_failed"
    assert len(calls) == noticing_promotion.MAX_PROMOTION_ATTEMPTS


def test_n3_transient_failure_then_success_promotes(tmp_path: Path) -> None:
    """Round-2 regression guard: one transient failed status must not make the notice terminal."""
    db = _promo_db(tmp_path, [_notice("b3b3b3b3b3b3b3b3")])
    _promote(db, lambda **kw: {"status": "failed"})
    uid = "12345678-1234-4234-8234-123456789abd"
    _promote(db, lambda **kw: {"status": "queued", "episode_id": uid})
    row = _row(db, "b3b3b3b3b3b3b3b3")
    assert row["state"] == "PROMOTED" and row["promoted_episode_uuid"] == uid


@pytest.mark.parametrize("ack", ["ep-1", "http://evil.example/x", "00000000-0000-4000-8000-00000000000A"])
def test_n4_non_uuid_ack_is_failed_ack_invalid_and_never_stored(tmp_path: Path, ack: str) -> None:
    db = _promo_db(tmp_path, [_notice("c1c1c1c1c1c1c1c1")])
    res = _promote(db, lambda **kw: {"status": "queued", "episode_id": ack})
    row = _row(db, "c1c1c1c1c1c1c1c1")
    assert row["state"] == "FAILED"
    assert row["promotion_error_code"] == "ack_invalid"
    assert row["promoted_episode_uuid"] is None
    assert res["failed"] == 1 and res["promoted"] == 0


def test_n4_control_a_lowercase_uuid_ack_is_promoted(tmp_path: Path) -> None:
    db = _promo_db(tmp_path, [_notice("c2c2c2c2c2c2c2c2")])
    uid = "12345678-1234-4234-8234-123456789abc"
    _promote(db, lambda **kw: {"status": "queued", "episode_id": uid})
    row = _row(db, "c2c2c2c2c2c2c2c2")
    assert row["state"] == "PROMOTED" and row["promoted_episode_uuid"] == uid


def test_n4_invalid_target_namespace_is_failed_namespace_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _promo_db(tmp_path, [_notice("c3c3c3c3c3c3c3c3")])
    monkeypatch.setattr(noticing_promotion, "resolve_promotion_namespace", lambda *a, **k: "bad ns/../x")
    calls: list[Any] = []
    res = _promote(db, lambda **kw: calls.append(kw) or {"status": "queued"})
    row = _row(db, "c3c3c3c3c3c3c3c3")
    assert row["state"] == "FAILED"
    assert row["promotion_error_code"] == "namespace_invalid"
    assert row["promotion_namespace"] is None
    assert calls == []
    assert res["failed"] == 1


# ---------------------------------------------------------------------------
# N5. lease loss / ownership revocation must abort, never count as a per-notice failure
# ---------------------------------------------------------------------------


class _LeaseLost(RuntimeError):
    pass


def test_n5_saga_revoked_from_ingest_propagates_and_notice_stays_promoting(tmp_path: Path) -> None:
    db = _promo_db(tmp_path, [_notice("d1d1d1d1d1d1d1d1")])
    with pytest.raises(SagaOwnershipRevoked):
        _promote(db, _raiser(SagaOwnershipRevoked("revoked")))
    row = _row(db, "d1d1d1d1d1d1d1d1")
    assert row["state"] == "PROMOTING"
    assert row["promotion_error_code"] is None


def test_n5_saga_revoked_from_queue_episode_propagates_async(tmp_path: Path) -> None:
    db = _promo_db(tmp_path, [_notice("d2d2d2d2d2d2d2d2")])

    async def queue_episode(*a: Any, **kw: Any) -> dict[str, Any]:
        raise SagaOwnershipRevoked("revoked")

    with pytest.raises(SagaOwnershipRevoked):
        asyncio.run(
            promote_open_notices_async(
                db, queue_episode=queue_episode, allowed_sources=_SRC, allowed_detectors=_DET
            )
        )
    row = _row(db, "d2d2d2d2d2d2d2d2")
    assert row["state"] == "PROMOTING" and row["promotion_error_code"] is None


def test_n5_require_lease_raising_propagates_before_any_ingest(tmp_path: Path) -> None:
    db = _promo_db(tmp_path, [_notice("d3d3d3d3d3d3d3d3")])
    calls: list[Any] = []

    def lost() -> None:
        raise _LeaseLost("lease lost")

    with pytest.raises(_LeaseLost):
        _promote(db, lambda **kw: calls.append(kw) or {"status": "queued"}, require_lease=lost)
    assert calls == []
    assert _row(db, "d3d3d3d3d3d3d3d3")["state"] == "OPEN"

    async def queue_episode(*a: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"status": "queued"}

    with pytest.raises(_LeaseLost):
        asyncio.run(
            promote_open_notices_async(
                db,
                queue_episode=queue_episode,
                allowed_sources=_SRC,
                allowed_detectors=_DET,
                require_lease=lost,
            )
        )
    assert calls == []
    assert _row(db, "d3d3d3d3d3d3d3d3")["state"] == "OPEN"


def test_n5_lease_lost_during_a_pass_aborts_the_pass_rather_than_failing_later_notices(
    tmp_path: Path,
) -> None:
    n1 = _notice("d4d4d4d4d4d4d4d4", noticed=_T0)
    n2 = dataclasses.replace(
        _notice("d5d5d5d5d5d5d5d5", noticed=_T0 + timedelta(minutes=1)),
        subject="ci/ctharvey_menhir/ci/lint",
    )
    db = _promo_db(tmp_path, [n1, n2])
    state = {"lost": False}
    calls: list[Any] = []

    def lease() -> None:
        if state["lost"]:
            raise _LeaseLost("lease lost")

    def ingest(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        state["lost"] = True
        return {"status": "queued", "episode_id": "12345678-1234-4234-8234-123456789abc"}

    with pytest.raises(_LeaseLost):
        _promote(db, ingest, require_lease=lease)
    assert len(calls) == 1
    assert _row(db, "d5d5d5d5d5d5d5d5")["state"] == "OPEN"


def _rebuild_db(tmp_path: Path) -> Path:
    return _new_db(tmp_path, "sched.db")


async def _noop_queue(*a: Any, **kw: Any) -> dict[str, Any]:
    return {"status": "queued"}


def test_n5_scheduler_rebuild_surfaces_lease_loss_after_a_generic_promotion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _rebuild_db(tmp_path)
    state = {"lost": False}

    def lease() -> None:
        if state["lost"]:
            raise _LeaseLost("lease lost")

    async def fake_promote(*a: Any, **kw: Any) -> dict[str, int]:
        state["lost"] = True
        raise RuntimeError("boom")

    monkeypatch.setattr(noticing_promotion, "promote_open_notices_async", fake_promote)
    with pytest.raises(_LeaseLost):
        asyncio.run(
            rebuild_noticing(
                db_path=db,
                ci_log=None,
                test_log=None,
                require_lease=lease,
                promotion_enabled=True,
                promotion_sources=["ci"],
                promotion_detectors=["shift"],
                queue_episode=_noop_queue,
            )
        )


def test_n5_scheduler_rebuild_control_generic_error_with_a_healthy_lease_is_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _rebuild_db(tmp_path)

    async def fake_promote(*a: Any, **kw: Any) -> dict[str, int]:
        raise RuntimeError("boom")

    monkeypatch.setattr(noticing_promotion, "promote_open_notices_async", fake_promote)
    result = asyncio.run(
        rebuild_noticing(
            db_path=db,
            ci_log=None,
            test_log=None,
            require_lease=lambda: None,
            promotion_enabled=True,
            promotion_sources=["ci"],
            promotion_detectors=["shift"],
            queue_episode=_noop_queue,
        )
    )
    assert "promotion" not in result


def test_n5_scheduler_rebuild_propagates_saga_ownership_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _rebuild_db(tmp_path)

    async def fake_promote(*a: Any, **kw: Any) -> dict[str, int]:
        raise SagaOwnershipRevoked("revoked")

    monkeypatch.setattr(noticing_promotion, "promote_open_notices_async", fake_promote)
    with pytest.raises(SagaOwnershipRevoked):
        asyncio.run(
            rebuild_noticing(
                db_path=db,
                ci_log=None,
                test_log=None,
                require_lease=lambda: None,
                promotion_enabled=True,
                promotion_sources=["ci"],
                promotion_detectors=["shift"],
                queue_episode=_noop_queue,
            )
        )


# ---------------------------------------------------------------------------
# N7. POST /api/noticing/deliver allowlist (any-of the two context tools)
# ---------------------------------------------------------------------------


def _deliver_request() -> Any:
    route = SimpleNamespace(path="/api/noticing/deliver")
    return SimpleNamespace(
        method="POST",
        scope={"route": route},
        url=SimpleNamespace(path="/api/noticing/deliver"),
    )


def _bind_allowlist(monkeypatch: pytest.MonkeyPatch, policy: frozenset[str]) -> None:
    monkeypatch.setattr(contracts, "get_request_tool_allowlist", lambda: policy)
    monkeypatch.setattr(contracts, "get_client_tool_allowlist", lambda: frozenset())


@pytest.mark.parametrize("tool", ["build_context", "recall_context_memories"])
def test_n7_deliver_is_allowed_for_either_context_tool(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    _bind_allowlist(monkeypatch, frozenset({tool}))
    asyncio.run(route_tools.enforce_route_tool_allowlist(_deliver_request()))  # no raise


def test_n7_deliver_is_refused_for_the_read_only_status_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_allowlist(monkeypatch, frozenset({"get_noticing_status"}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route_tools.enforce_route_tool_allowlist(_deliver_request()))
    assert exc.value.status_code == 403


def test_n7_deliver_is_refused_for_an_unrelated_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_allowlist(monkeypatch, frozenset({"recall_memories"}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route_tools.enforce_route_tool_allowlist(_deliver_request()))
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# N8. a future-dated stored built_at must not block later rebuilds
# ---------------------------------------------------------------------------


def test_n8_future_dated_snapshot_does_not_block_a_real_clock_rebuild(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    real_now = datetime.now(UTC)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        for k in range(6):
            _insert_mcp(
                conn, "proj", real_now - timedelta(days=1) + timedelta(hours=k), op="recall", dur=100
            )
        conn.commit()

    future = real_now + timedelta(days=2)
    first = rebuild_noticing_sync(db, ci_log=None, test_log=None, now=future)
    assert first["baselines_written"] > 0
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT MAX(built_at) FROM noticing_baselines").fetchone()[0] == future.isoformat()

    second_now = datetime.now(UTC)
    second = rebuild_noticing_sync(db, ci_log=None, test_log=None, now=second_now)
    assert not second.get("stale_snapshot")
    assert second["baselines_written"] > 0
    with contextlib.closing(sqlite3.connect(db)) as conn:
        built = {r[0] for r in conn.execute("SELECT DISTINCT built_at FROM noticing_baselines")}
    assert built == {second_now.isoformat()}, "the future-dated rows must have been replaced"


# ---------------------------------------------------------------------------
# N9. an over-long habituation key must not abort the rebuild
# ---------------------------------------------------------------------------


def test_n9_long_namespace_and_subject_never_abort_the_rebuild(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    ns = "n" * 128
    op_a = "o" * 64
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    slow_from = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
    end = datetime(2026, 11, 9, 11, 0, tzinfo=UTC)
    _fill_two_streams(
        db,
        ns=ns,
        op_a=op_a,
        op_b="p" * 64,
        start=start,
        end=end,
        a_value=lambda t: (900 if t >= slow_from else 50) + (t.minute % 7),
    )
    res = rebuild_noticing_sync(
        db, ci_log=None, test_log=None, now=datetime(2026, 11, 9, 11, 30, tzinfo=UTC)
    )
    assert res["baselines_written"] > 0
    assert res["states_skipped"] >= 0
    with contextlib.closing(sqlite3.connect(db)) as conn:
        keys = [r[0] for r in conn.execute("SELECT key FROM noticing_state")]
    assert keys, "the fixture must produce habituation state"
    assert all(len(k) <= 256 for k in keys)


# ---------------------------------------------------------------------------
# N11. weekly digest notice_counts survive an unchanged-data rebuild
# ---------------------------------------------------------------------------

_CI_BASE = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
_PYTEST_ONSET = _CI_BASE + timedelta(days=5, hours=6)


def _ci_row(job: str, ts: datetime, secs: float, run_id: int) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "job_id": run_id + 1,
        "repo": "ctharvey/menhir",
        "workflow": "CI",
        "job": job,
        "conclusion": "success",
        "started_at": ts.isoformat(),
        "completed_at": (ts + timedelta(seconds=secs)).isoformat(),
        "duration_ms": secs * 1000.0,
    }


def _ci_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    rid = 1000
    for job in ("pytest", "lint"):
        for i in range(40):
            rows.append(_ci_row(job, _CI_BASE + timedelta(hours=i * 3), 60 + (i % 5), rid))
            rid += 2
    for i in range(10):
        rows.append(_ci_row("pytest", _PYTEST_ONSET + timedelta(minutes=i * 5), 240, rid))
        rid += 2
    for i in range(10):
        rows.append(_ci_row("pytest", _PYTEST_ONSET + timedelta(hours=1 + i), 61, rid))
        rid += 2
    return rows


def _digest_counts(db: Path) -> dict[tuple[str, str, str, str], dict[str, int]]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return {
            (r[0], r[1], r[2], r[3]): json.loads(r[4])
            for r in conn.execute(
                "SELECT namespace, subject, signal, week_start, notice_counts_json FROM noticing_digests"
            )
        }


def test_n11_digest_notice_counts_unchanged_by_a_second_rebuild_over_unchanged_data(
    tmp_path: Path,
) -> None:
    """Pre-fix the digest counted only the second run's *new* notices (none), zeroing the counts."""
    db = _new_db(tmp_path)
    ci = tmp_path / "ci.jsonl"
    ci.write_text("\n".join(json.dumps(r) for r in _ci_rows()) + "\n", encoding="utf-8")
    t0 = _PYTEST_ONSET + timedelta(hours=12)

    first = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0)
    assert first["notices_inserted"] >= 1
    before = _digest_counts(db)
    assert any(c for c in before.values()), "the fixture must produce digest notice_counts"

    second = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0 + timedelta(hours=7))
    assert second["notices_inserted"] == 0  # unchanged data: nothing new to insert
    assert _digest_counts(db) == before


# ---------------------------------------------------------------------------
# N17. hook deliver-URL resolution
# ---------------------------------------------------------------------------

_HOOKS_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "hooks")
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)
import menhir_turn_evidence_common as hook_common  # noqa: E402


@pytest.mark.parametrize(
    "bad",
    ["file:///etc/passwd", "javascript:x", "ftp://host/api/noticing/deliver", "http:///no-host", "//host/x"],
)
def test_n17_non_http_deliver_url_is_ignored_for_the_backend_derived_url(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("MENHIR_NOTICING_DELIVER_URL", bad)
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://backend.example:8443/")
    assert hook_common.resolve_noticing_deliver_url() == "https://backend.example:8443/api/noticing/deliver"


def test_n17_explicit_https_deliver_url_is_used_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_NOTICING_DELIVER_URL", "https://host/api/noticing/deliver")
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://backend.example:8443")
    assert hook_common.resolve_noticing_deliver_url() == "https://host/api/noticing/deliver"


# ---------------------------------------------------------------------------
# Round 3. R3-1: stopped decided at the hour start on both paths; R3-2: outage cannot exhaust
# ---------------------------------------------------------------------------


def test_r3_1_stopped_alarm_is_not_raised_on_the_rebuild_clock_alone(tmp_path: Path) -> None:
    """tool_a every 50 min, last call 10:50, back at 14:50. Measured from the check time, a 14:45
    rebuild saw a 3.9h gap (alarm) that no later replay reproduces, so it was never cleared."""
    db = _new_db(tmp_path)
    stop_a = datetime(2026, 11, 9, 10, 50, tzinfo=UTC)
    return_a = datetime(2026, 11, 9, 14, 50, tzinfo=UTC)
    end = datetime(2026, 11, 9, 17, 0, tzinfo=UTC)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        t = stop_a - timedelta(minutes=50 * 243)
        while t <= end:
            if t <= stop_a or t >= return_a:
                _insert_mcp(conn, "proj", t, op="tool_a", dur=50)
            t += timedelta(minutes=50)
        t = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
        while t <= end:
            _insert_mcp(conn, "proj", t + timedelta(minutes=1), op="tool_b", dur=50)
            t += timedelta(minutes=10)
        conn.commit()

    for hh, mm in ((14, 45), (15, 10), (16, 10)):
        rebuild_noticing_sync(
            db, ci_log=None, test_log=None, now=datetime(2026, 11, 9, hh, mm, tzinfo=UTC)
        )
        stopped = _notices(db, "WHERE subject = 'tool/tool_a' AND detector = 'stopped' AND kind = 'stopped'")
        cleared = _notices(db, "WHERE subject = 'tool/tool_a' AND detector = 'stopped' AND kind = 'cleared'")
        # Either no alarm, or an alarm that a later replay also holds and clears: never an orphan.
        assert len(stopped) == len(cleared) or (hh, mm) == (14, 45) and not stopped, (hh, mm)


def test_r3_2_an_outage_on_a_fresh_notice_never_exhausts_its_retries(tmp_path: Path) -> None:
    fresh = _T0 + timedelta(days=1)  # _promote's clock: the notice is 0h old
    db = _promo_db(tmp_path, [_notice("e1e1e1e1e1e1e1e1", noticed=fresh)])
    for _ in range(noticing_promotion.MAX_PROMOTION_ATTEMPTS * 2):
        _promote(db, lambda **kw: {"status": "failed"})
    row = _row(db, "e1e1e1e1e1e1e1e1")
    assert row["state"] == "PROMOTING" and row["promotion_error_code"] is None
    uid = "12345678-1234-4234-8234-123456789abe"
    _promote(db, lambda **kw: {"status": "queued", "episode_id": uid})
    assert _row(db, "e1e1e1e1e1e1e1e1")["state"] == "PROMOTED"
