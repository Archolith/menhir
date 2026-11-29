"""End-to-end offline tests for scripts/replay_noticing.py."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from menhir.infrastructure.telemetry.store import McpTelemetryStore

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import replay_noticing


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_replay_end_to_end_incidents_readonly_and_deterministic(tmp_path: Path) -> None:
    db_path = tmp_path / "sidecar.db"
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()

    base = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    # 15 days total: first 5 days warm-up, last 10 days scored.
    # Planted incidents:
    #   1) LLM extract_entities latency triples on day 8 for 6 hours
    #   2) New LLM error_code right after a server restart marker on day 9
    #   3) CI offline-tests job duration triples on day 10
    #   4) Local test suite skipped_count spikes on day 11
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        call_seq = 0
        for day in range(15):
            for hour in range(0, 24, 3):
                ts = base + timedelta(days=day, hours=hour)
                dur = 9500 if (day == 8 and 6 <= hour <= 18) else 3000 + (call_seq % 4) * 50
                conn.execute(
                    """
                    INSERT INTO llm_usage_events (
                        call_id, recorded_at, run_id, operation, kind, model,
                        endpoint, status, duration_ms, error
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"call-{call_seq}",
                        ts.isoformat(),
                        "extract_entities",
                        "chat",
                        "gpt-4o-mini",
                        "https://api.openai.com/v1",
                        "completed",
                        dur,
                        "SENTINEL_NEVER_LEAK",
                    ),
                )
                call_seq += 1

        restart_ts = base + timedelta(days=9, hours=10)
        conn.execute(
            "INSERT INTO lifecycle_events (recorded_at, phase, event, status) VALUES (?, ?, ?, ?)",
            (restart_ts.isoformat(), "runtime_init", "startup", "ok"),
        )
        conn.execute(
            """
            INSERT INTO llm_usage_events (
                call_id, recorded_at, run_id, operation, kind, model,
                endpoint, status, duration_ms, error_code, error
            ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "call-novel-err",
                (restart_ts + timedelta(minutes=30)).isoformat(),
                "extract_entities",
                "chat",
                "gpt-4o-mini",
                "https://api.openai.com/v1",
                "failed",
                400,
                "ServiceUnavailable:503",
                "SENTINEL_NEVER_LEAK",
            ),
        )
        # Planted stopped-tool incident: tool/recall_memories runs 3x/hour for days 0..10,
        # then stops on day 11 while tool/add_memory keeps running every hour through day 14.
        for day in range(15):
            for hour in range(24):
                ts = base + timedelta(days=day, hours=hour)
                conn.execute(
                    """
                    INSERT INTO mcp_events (
                        started_at, completed_at, duration_ms, operation, kind, success,
                        namespace, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (ts + timedelta(minutes=10)).isoformat(),
                        (ts + timedelta(minutes=10, seconds=1)).isoformat(),
                        120,
                        "add_memory",
                        "tool",
                        1,
                        "default",
                        "SENTINEL_NEVER_LEAK",
                    ),
                )
                if day <= 10:
                    for m in (5, 25, 45):
                        conn.execute(
                            """
                            INSERT INTO mcp_events (
                                started_at, completed_at, duration_ms, operation, kind, success,
                                namespace, error
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                (ts + timedelta(minutes=m)).isoformat(),
                                (ts + timedelta(minutes=m, seconds=1)).isoformat(),
                                80,
                                "recall_memories",
                                "tool",
                                1,
                                "default",
                                "SENTINEL_NEVER_LEAK",
                            ),
                        )
        conn.commit()

    # CI runs JSONL: steady 180s for days 0..9, then 600s on day 10 (6 runs)
    ci_path = tmp_path / "ci.jsonl"
    ci_rows = []
    for day in range(15):
        for slot in range(4):
            ts = base + timedelta(days=day, hours=slot * 6)
            dur = 600_000 if day == 10 else 180_000 + (slot * 2000)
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
                    "event": "pull_request",
                    "branch_kind": "pr",
                }
            )
    # Extra bursts on day 10 so >=5 obs fall in recent window
    for extra in range(5):
        ts = base + timedelta(days=10, hours=12, minutes=extra * 10)
        ci_rows.append(
            {
                "repo": "Archolith/menhir",
                "workflow": "tests",
                "job": "offline-tests",
                "run_id": f"r10_extra_{extra}",
                "job_id": f"j10_extra_{extra}",
                "started_at": ts.isoformat(),
                "completed_at": (ts + timedelta(minutes=10)).isoformat(),
                "duration_ms": 600_000,
                "conclusion": "success",
                "event": "pull_request",
                "branch_kind": "pr",
            }
        )
    ci_path.write_text("\n".join(json.dumps(r) for r in ci_rows) + "\n", encoding="utf-8")

    # Local test runs JSONL: steady 0 skipped for days 0..10, then 90 skipped on day 11
    test_path = tmp_path / "tests.jsonl"
    test_rows = []
    for day in range(15):
        for slot in range(4):
            ts = base + timedelta(days=day, hours=slot * 6)
            test_rows.append(
                {
                    "run_id": f"t{day}_{slot}",
                    "repo": "menhir",
                    "suite": "tests/test_core.py",
                    "at": ts.isoformat(),
                    "duration_ms": 2000,
                    "exit_code": 0,
                    "collected": 100,
                    "passed": 100,
                    "failed": 0,
                    "skipped": 0,
                }
            )
    for extra in range(5):
        ts = base + timedelta(days=11, hours=12, minutes=extra * 5)
        test_rows.append(
            {
                "run_id": f"t11_skip_{extra}",
                "repo": "menhir",
                "suite": "tests/test_core.py",
                "at": ts.isoformat(),
                "duration_ms": 500,
                "exit_code": 0,
                "collected": 100,
                "passed": 10,
                "failed": 0,
                "skipped": 90,
            }
        )
    test_path.write_text("\n".join(json.dumps(r) for r in test_rows) + "\n", encoding="utf-8")

    before_hash = _sha256(db_path)
    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"

    argv_base = [
        "--db",
        str(db_path),
        "--ci-log",
        str(ci_path),
        "--test-log",
        str(test_path),
        "--days",
        "10",
        "--sources",
        "llm,mcp,ci,tests",
    ]
    assert replay_noticing.main([*argv_base, "--out", str(out1)]) == 0
    assert replay_noticing.main([*argv_base, "--out", str(out2)]) == 0

    # Sidecar DB must be byte-identical after read-only replay.
    assert _sha256(db_path) == before_hash

    # Deterministic JSONL output across repeated runs.
    jsonl1 = (out1 / "notices.jsonl").read_text(encoding="utf-8")
    jsonl2 = (out2 / "notices.jsonl").read_text(encoding="utf-8")
    assert jsonl1 == jsonl2

    # Zero sentinel leaks in any output file.
    md_text = (out1 / "notices.md").read_text(encoding="utf-8")
    cov_text = (out1 / "coverage.md").read_text(encoding="utf-8")
    assert "SENTINEL_NEVER_LEAK" not in jsonl1
    assert "SENTINEL_NEVER_LEAK" not in md_text
    assert "SENTINEL_NEVER_LEAK" not in cov_text

    records = [json.loads(line) for line in jsonl1.splitlines() if line.strip()]
    actual_set = {(r["kind"], r["subject"], r["signal"], r["detector"]) for r in records}
    expected_set = {
        ("shift_up", "llm/chat/extract_entities/gpt_4o_mini/openai/run=live", "duration_ms", "shift"),
        ("adapted", "llm/chat/extract_entities/gpt_4o_mini/openai/run=live", "duration_ms", "shift"),
        ("novel", "llm/chat/extract_entities/gpt_4o_mini/openai/run=live", "error_code", "novel"),
        ("shift_up", "ci/archolith_menhir/tests/offline_tests", "duration_ms", "shift"),
        ("cleared", "ci/archolith_menhir/tests/offline_tests", "duration_ms", "shift"),
        ("shift_up", "test/menhir/test_core", "skipped_count", "shift"),
        ("cleared", "test/menhir/test_core", "skipped_count", "shift"),
        ("shift_down", "test/menhir/test_core", "duration_ms", "shift"),
        ("cleared", "test/menhir/test_core", "duration_ms", "shift"),
        ("rate_up", "test/menhir/test_core", "runs", "burst"),
        ("cleared", "test/menhir/test_core", "runs", "burst"),
        ("stopped", "tool/recall_memories", "calls", "stopped"),
        ("adapted", "tool/recall_memories", "calls", "stopped"),
    }
    assert actual_set == expected_set

    novel_err = next(r for r in records if r["kind"] == "novel" and r["signal"] == "error_code")
    assert novel_err["after_event"] is not None

    # Every notice must carry non-empty evidence refs that resolve to real rows.
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        llm_ids = {str(row[0]) for row in conn.execute("SELECT call_id FROM llm_usage_events")}
        mcp_ids = {str(row[0]) for row in conn.execute("SELECT id FROM mcp_events")}
    ci_ids = {f"{r['run_id']}:{r['job_id']}" for r in ci_rows}
    test_ids = {str(r["run_id"]) for r in test_rows}
    valid_refs = {
        "llm_usage_events": llm_ids,
        "mcp_events": mcp_ids,
        "ci_runs": ci_ids,
        "test_runs": test_ids,
    }
    for rec in records:
        assert rec["evidence"], f"Notice {rec['notice_id']} ({rec['kind']}) has empty evidence"
        for tbl, key in rec["evidence"]:
            assert tbl in valid_refs and str(key) in valid_refs[tbl], f"Unresolved ref {tbl}:{key}"

    # Verify --score parses filled-in ratings.
    # Follow-up kinds (adapted/cleared) are excluded from scoring, so rate only the first three
    # scored notices (yes, yes, no) regardless of how follow-ups interleave by day.
    fills = iter(["yes", "yes", "no"])
    rated_lines: list[str] = []
    scored_notice = False
    for line in md_text.split("\n"):
        if line.startswith("- **["):
            scored_notice = not (" `adapted` " in line or " `cleared` " in line)
        elif scored_notice and line == "  - rating: ":
            fill = next(fills, None)
            if fill is not None:
                line = f"  - rating: {fill}"
            scored_notice = False
        rated_lines.append(line)
    rated_md = "\n".join(rated_lines)
    rated_path = tmp_path / "rated.md"
    rated_path.write_text(rated_md, encoding="utf-8")
    summary = replay_noticing.score_ratings(rated_path)
    assert summary["overall"]["yes"] == 2
    assert summary["overall"]["no"] == 1
    assert summary["overall"]["total"] == 3
