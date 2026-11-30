"""Offline unit tests for P1 noticing scheduler job and P0/P1 equivalence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

from menhir.infrastructure.telemetry.noticing_store import (
    fetch_noticing_baselines,
    fetch_noticing_notices,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.maintenance_scheduler import MaintenanceScheduler
from menhir.services.noticing_service import rebuild_noticing_sync
from menhir.services.scheduler_tasks import rebuild_noticing

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import replay_noticing


def test_scheduler_registers_rebuild_noticing_only_when_enabled() -> None:
    sched_off = MaintenanceScheduler(
        ingest_service=MagicMock(),
        graph_adapter=MagicMock(),
        noticing_enabled=False,
    )
    assert "rebuild_noticing" not in sched_off._jobs

    sched_on = MaintenanceScheduler(
        ingest_service=MagicMock(),
        graph_adapter=MagicMock(),
        noticing_enabled=True,
        noticing_interval_s=900.0,
    )
    assert "rebuild_noticing" in sched_on._jobs
    assert sched_on._jobs["rebuild_noticing"].interval_s == 900.0


def test_p0_p1_equivalence_and_idempotent_rerun(tmp_path: Path) -> None:
    db_path = tmp_path / "sidecar.db"
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()

    base = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    ref_now = base + timedelta(days=10)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        seq = 0
        for day in range(10):
            for hour in range(0, 24, 3):
                ts = base + timedelta(days=day, hours=hour)
                dur = 9500 if (day == 7 and 6 <= hour <= 18) else 3000 + (seq % 3) * 40
                conn.execute(
                    """
                    INSERT INTO llm_usage_events (
                        call_id, recorded_at, run_id, operation, kind, model,
                        endpoint, status, duration_ms
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"c-{seq}",
                        ts.isoformat(),
                        "extract_entities",
                        "chat",
                        "gpt-4o-mini",
                        "https://api.openai.com/v1",
                        "completed",
                        dur,
                    ),
                )
                seq += 1
        conn.commit()

    ci_path = tmp_path / "ci.jsonl"
    ci_rows = []
    for day in range(10):
        for slot in range(4):
            ts = base + timedelta(days=day, hours=slot * 6)
            dur = 500_000 if day == 8 else 150_000
            ci_rows.append(
                {
                    "repo": "Archolith/menhir",
                    "workflow": "tests",
                    "job": "offline-tests",
                    "run_id": f"r{day}_{slot}",
                    "job_id": f"j{day}_{slot}",
                    "started_at": ts.isoformat(),
                    "completed_at": (ts + timedelta(milliseconds=dur)).isoformat(),
                    "duration_ms": dur,
                    "conclusion": "success",
                }
            )
    for extra in range(5):
        ts = base + timedelta(days=8, hours=12, minutes=extra * 10)
        ci_rows.append(
            {
                "repo": "Archolith/menhir",
                "workflow": "tests",
                "job": "offline-tests",
                "run_id": f"r8x_{extra}",
                "job_id": f"j8x_{extra}",
                "started_at": ts.isoformat(),
                "completed_at": (ts + timedelta(minutes=8)).isoformat(),
                "duration_ms": 500_000,
                "conclusion": "success",
            }
        )
    ci_path.write_text("\n".join(json.dumps(r) for r in ci_rows) + "\n", encoding="utf-8")

    # P0 replay over the full 10-day window
    p0_notices, _, p0_engine, _, _ = replay_noticing.run_replay(
        db_path=db_path,
        ci_log=ci_path,
        sources=("llm", "failures", "revisions", "mcp", "ci"),
        days=10,
        detector="shift",
        until=ref_now,
    )

    # P1 rebuild at the exact same timestamp `ref_now`
    res1 = rebuild_noticing_sync(db_path, ci_log=ci_path, now=ref_now)
    assert res1["baselines_written"] > 0
    assert res1["digests_written"] > 0
    assert res1["notices_inserted"] == len(p0_notices)

    # Re-running over unchanged data inserts 0 new notices.
    res2 = rebuild_noticing_sync(db_path, ci_log=ci_path, now=ref_now)
    assert res2["notices_inserted"] == 0

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        p1_notices = fetch_noticing_notices(conn)
        p1_baselines = fetch_noticing_baselines(conn)
        p1_states = {
            row[0]: row[1]
            for row in conn.execute("SELECT key, state FROM noticing_state").fetchall()
        }

    # P0/P1 equivalence: identical notice IDs and identical habituation states.
    assert {n["notice_id"] for n in p1_notices} == {n.notice_id for n in p0_notices}
    assert p1_states == {k: e.state for k, e in p0_engine.habituation.entries.items()}
    assert any(b["subject"] == "ci/archolith_menhir/tests/offline_tests" for b in p1_baselines)

    # Async scheduler task wrapper runs cleanly on worker thread.
    async_res = asyncio.run(rebuild_noticing(db_path=db_path, ci_log=ci_path))
    assert async_res["baselines_written"] > 0

    # Rebuild 19 days later (all old rows outside 18-day window) reconciles expired alarms.
    later = ref_now + timedelta(days=19)
    rebuild_noticing_sync(db_path, ci_log=ci_path, now=later)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        remaining_states = conn.execute("SELECT key FROM noticing_state").fetchall()
        assert remaining_states == []


def test_closed_weekly_digest_preserved_after_early_rows_age_out(tmp_path: Path) -> None:
    db_path = tmp_path / "digest_preserve.db"
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()

    # Monday 2026-11-02 through Sunday 2026-11-08 (7 daily rows -> 6-day span).
    week1_monday = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        for d in range(7):
            ts = week1_monday + timedelta(days=d)
            conn.execute(
                """
                INSERT INTO llm_usage_events (
                    call_id, recorded_at, run_id, operation, kind, model,
                    endpoint, status, duration_ms
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (f"wk-{d}", ts.isoformat(), "extract", "chat", "gpt-4o-mini", "https://api.openai.com/v1", "completed", 1000 + d * 10),
            )
        conn.commit()

    # Day 7 rebuild: full week1 is inside the 18-day window -> complete digest saved (span_days == 6.0).
    rebuild_noticing_sync(db_path, now=week1_monday + timedelta(days=7))
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        row_day7 = conn.execute(
            "SELECT normal_json FROM noticing_digests WHERE signal = 'duration_ms'"
        ).fetchone()
    assert row_day7 is not None
    assert json.loads(row_day7[0])["span_days"] == 6.0

    # Day 22 rebuild: since = Nov 24 - 18d = Nov 6 -> only Nov 6..8 remain in window (partial slice).
    # Complete week1 digest must NOT be clobbered by the partial 2-day slice!
    rebuild_noticing_sync(db_path, now=week1_monday + timedelta(days=22))
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        row_day22 = conn.execute(
            "SELECT normal_json FROM noticing_digests WHERE signal = 'duration_ms'"
        ).fetchone()
    assert row_day22 is not None
    assert json.loads(row_day22[0])["span_days"] == 6.0
