"""Offline tests for menhir.services.noticing_adapters and CI/test capture helpers."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path

from menhir.domain.noticing import Outcome
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.noticing_adapters import (
    AdapterStats,
    iter_ci_runs,
    iter_failures,
    iter_llm_usage,
    iter_mcp_events,
    iter_restart_markers,
    iter_revisions,
    iter_test_runs,
    merge_streams,
)
from tests._noticing_timing_hook import derive_suite_label

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
from fetch_ci_noticing_snapshot import extract_job_records

_SENTINELS = (
    "SENTINEL_LLM_ERROR_SECRET",
    "SENTINEL_PROVIDER_JSON_SECRET",
    "SENTINEL_FAILURE_ERROR_SECRET",
    "SENTINEL_FAILURE_DETAILS_SECRET",
    "SENTINEL_REV_OLD_SECRET",
    "SENTINEL_REV_NEW_SECRET",
    "SENTINEL_MCP_ERROR_SECRET",
    "SENTINEL_MCP_PREVIEW_SECRET",
    "secret-private-host.internal.corp",
)


def test_sidecar_adapters_mapping_bench_split_and_no_sentinel_leak(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry.db"
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO llm_usage_events (
                call_id, recorded_at, run_id, episode_uuid, operation, kind, model,
                endpoint, status, duration_ms, provider_usage_json, error, error_code, service_tier
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "c1",
                "2026-11-20T10:00:00Z",
                None,
                "ep-1",
                "extract_entities",
                "chat",
                "gpt-4o-mini",
                "https://secret-private-host.internal.corp/v1",
                "completed",
                1250,
                '{"secret":"SENTINEL_PROVIDER_JSON_SECRET"}',
                "SENTINEL_LLM_ERROR_SECRET",
                None,
                "default",
            ),
        )
        # Bench row (run_id set) -> excluded unless include_bench=True
        conn.execute(
            """
            INSERT INTO llm_usage_events (
                call_id, recorded_at, run_id, episode_uuid, operation, kind, model,
                endpoint, status, duration_ms, error_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "c2",
                "2026-11-20T10:05:00Z",
                "bench-run-42",
                "ep-2",
                "extract_entities",
                "chat",
                "gpt-4o-mini",
                "https://api.openai.com/v1",
                "failed",
                500,
                "RateLimitError:429",
            ),
        )
        conn.execute(
            """
            INSERT INTO failure_events (
                recorded_at, operation, episode_uuid, classification,
                processing_attempt, error_type, error, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-11-20T10:10:00Z",
                "enrichment",
                "ep-3",
                "transient",
                2,
                "TimeoutError",
                "SENTINEL_FAILURE_ERROR_SECRET",
                '{"raw":"SENTINEL_FAILURE_DETAILS_SECRET"}',
            ),
        )
        conn.execute(
            """
            INSERT INTO memory_revisions (
                recorded_at, node_uuid, field, old_value, new_value, changed_by, episode_uuid
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-11-20T10:15:00Z",
                "550e8400-e29b-41d4-a716-446655440000",
                "content",
                "SENTINEL_REV_OLD_SECRET",
                "SENTINEL_REV_NEW_SECRET",
                "consolidator",
                "ep-4",
            ),
        )
        # Scope revision must be excluded
        conn.execute(
            """
            INSERT INTO memory_revisions (
                recorded_at, node_uuid, field, old_value, new_value, changed_by
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("2026-11-20T10:16:00Z", "node-2", "scope", "SESSION", "PERSISTENT", "consolidator"),
        )
        conn.execute(
            """
            INSERT INTO mcp_events (
                started_at, completed_at, duration_ms, operation, kind, success,
                error, payload_preview, stage, namespace, client_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-11-20T10:20:00Z",
                "2026-11-20T10:20:01Z",
                210,
                "recall_memories",
                "tool",
                0,
                "SENTINEL_MCP_ERROR_SECRET",
                "SENTINEL_MCP_PREVIEW_SECRET",
                "timeout",
                "archolith",
                "claude",
            ),
        )
        # Denied MCP event must not emit Outcome.FAIL
        conn.execute(
            """
            INSERT INTO mcp_events (
                started_at, completed_at, duration_ms, operation, kind, success,
                stage, namespace
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-11-20T10:21:00Z",
                "2026-11-20T10:21:00Z",
                5,
                "delete_namespace",
                "tool",
                0,
                "denied",
                "archolith",
            ),
        )
        conn.execute(
            """
            INSERT INTO lifecycle_events (recorded_at, phase, event, status)
            VALUES (?, ?, ?, ?)
            """,
            ("2026-11-20T09:50:00Z", "runtime_init", "startup", "ok"),
        )
        conn.commit()

    stats = AdapterStats()
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        llm_live = list(iter_llm_usage(conn, include_bench=False, stats=stats))
        llm_all = list(iter_llm_usage(conn, include_bench=True))
        fails = list(iter_failures(conn, stats=stats))
        revs = list(iter_revisions(conn, stats=stats))
        mcps = list(iter_mcp_events(conn, stats=stats))
        restarts = iter_restart_markers(conn)

    assert stats.skipped_bench == 1
    assert any(o.signal == "duration_ms" and o.value == 1250.0 and "run=live" in o.subject for o in llm_live)
    assert any("run=bench" in o.subject and o.signal == "error_code" for o in llm_all)
    assert any(o.signal == "attempt" and o.value == Outcome.RETRY for o in fails)
    assert any(o.subject == "revision/content" for o in revs)
    assert not any("scope" in o.subject for o in revs)
    assert any(o.signal == "error_kind" and o.value == "timeout" and o.namespace == "archolith" for o in mcps)
    assert not any(
        o.subject == "tool/delete_namespace" and o.signal == "outcome" and o.value == Outcome.FAIL
        for o in mcps
    )
    assert len(restarts) == 1

    # Sentinel leak assertion across every emitted observation
    serialized = "\n".join(repr(o) for o in merge_streams(llm_all, fails, revs, mcps))
    for sentinel in _SENTINELS:
        assert sentinel not in serialized


def test_missing_table_tolerance() -> None:
    conn = sqlite3.connect(":memory:")
    stats = AdapterStats()
    assert list(iter_llm_usage(conn, stats=stats)) == []
    assert list(iter_failures(conn, stats=stats)) == []
    assert list(iter_revisions(conn, stats=stats)) == []
    assert list(iter_mcp_events(conn, stats=stats)) == []
    assert iter_restart_markers(conn) == []
    assert set(stats.missing_tables) == {
        "llm_usage_events",
        "failure_events",
        "memory_revisions",
        "mcp_events",
    }


def test_ci_runs_and_test_runs_adapters_and_snapshot_extractor(tmp_path: Path) -> None:
    # Verify GitHub API payload extractor strips non-identifier fields and computes duration_ms.
    extracted = extract_job_records(
        repo="Archolith/menhir",
        run={"id": 1001, "name": "Tests", "event": "pull_request", "head_branch": "feat/secret-branch"},
        jobs=[
            {
                "id": 2001,
                "name": "offline-tests",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-11-20T10:00:00Z",
                "completed_at": "2026-11-20T10:02:30Z",
            },
            {
                "id": 2002,
                "name": "lint",
                "status": "completed",
                "conclusion": "timed_out",
                "started_at": "2026-11-20T10:00:00Z",
                "completed_at": "2026-11-20T10:05:00Z",
            },
        ],
    )
    assert len(extracted) == 2
    assert extracted[0]["duration_ms"] == 150_000
    assert extracted[0]["branch_kind"] == "pr"
    assert "secret-branch" not in json.dumps(extracted)

    ci_file = tmp_path / "ci.jsonl"
    ci_file.write_text("\n".join(json.dumps(r) for r in extracted) + "\n", encoding="utf-8")
    ci_obs = list(iter_ci_runs(ci_file))
    assert any(
        o.subject.startswith("ci/archolith_menhir/tests/offline_tests/b/")  # PR runs key per branch token
        and o.signal == "duration_ms"
        and o.value == 150_000.0
        for o in ci_obs
    )
    assert any(
        o.subject.startswith("ci/archolith_menhir/tests/lint/b/")  # PR runs key per branch token
        and o.signal == "conclusion"
        and o.value == "timed_out"
        for o in ci_obs
    )
    assert not any(o.signal == "runs" for o in ci_obs)

    # Cancelled emits conclusion=cancelled (no outcome=FAIL); skipped emits nothing.
    extra_ci = tmp_path / "ci_extra.jsonl"
    extra_ci.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "repo": "Archolith/menhir",
                        "workflow": "tests",
                        "job": "lint",
                        "run_id": "10",
                        "job_id": "100",
                        "completed_at": "2026-11-20T12:00:00Z",
                        "duration_ms": 1000,
                        "conclusion": "cancelled",
                    }
                ),
                json.dumps(
                    {
                        "repo": "Archolith/menhir",
                        "workflow": "tests",
                        "job": "lint",
                        "run_id": "11",
                        "job_id": "101",
                        "completed_at": "2026-11-20T12:05:00Z",
                        "duration_ms": 0,
                        "conclusion": "skipped",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    extra_obs = list(iter_ci_runs(extra_ci))
    assert len(extra_obs) == 1
    assert extra_obs[0].signal == "conclusion" and extra_obs[0].value == "cancelled"

    test_file = tmp_path / "tests.jsonl"
    test_file.write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "repo": "menhir",
                "suite": "tests/test_noticing_domain.py",
                "at": "2026-11-20T11:00:00Z",
                "duration_ms": 820,
                "exit_code": 0,
                "collected": 12,
                "passed": 12,
                "failed": 0,
                "skipped": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    test_obs = list(iter_test_runs(test_file))
    assert any(
        o.subject == "test/menhir/test_noticing_domain"
        and o.signal == "duration_ms"
        and o.value == 820.0
        for o in test_obs
    )
    assert any(o.signal == "test_count" and o.value == 12.0 for o in test_obs)
    assert any(o.signal == "skipped_count" and o.value == 0.0 for o in test_obs)


def test_derive_suite_label_strips_paths() -> None:
    assert derive_suite_label([]) == "full_suite"
    assert derive_suite_label(["-q", "tests/test_noticing_domain.py::test_foo"]) == "test_noticing_domain"
    assert derive_suite_label(["tests/a.py", "tests/b.py"]) == "multi_2_targets"


def test_ci_matrix_job_names_normalized_and_templates_rejected(tmp_path: Path) -> None:
    ci_file = tmp_path / "matrix.jsonl"
    rows = [
        {
            "repo": "Archolith/menhir",
            "workflow": "tests",
            "job": "offline-tests (ubuntu-latest, py3.13)",
            "run_id": "1",
            "job_id": "10",
            "completed_at": "2026-11-28T10:00:00Z",
            "duration_ms": 120000,
            "conclusion": "success",
        },
        {
            "repo": "Archolith/menhir",
            "workflow": "tests",
            "job": "offline-tests (${{ matrix.os }}, py${{ matrix.python }})",
            "run_id": "2",
            "job_id": "20",
            "completed_at": "2026-11-28T10:05:00Z",
            "duration_ms": 0,
            "conclusion": "cancelled",
        },
    ]
    ci_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    stats = AdapterStats()
    obs = list(iter_ci_runs(ci_file, stats=stats))
    assert any(
        o.subject == "ci/archolith_menhir/tests/offline_tests_ubuntu_latest_py3.13"
        and o.signal == "duration_ms"
        for o in obs
    )
    assert stats.dropped_normalization.get("ci", 0) == 1


def test_mcp_ephemeral_sprint_namespaces_skipped_unless_include_bench(tmp_path: Path) -> None:
    db_path = tmp_path / "ephemeral.db"
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO mcp_events (
                started_at, completed_at, duration_ms, operation, kind, success, stage, namespace
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("2026-11-28T10:00:00Z", "2026-11-28T10:00:01Z", 100, "add_todo", "tool", 0, "failed", "sprint_eval_run1"),
        )
        conn.commit()

    stats = AdapterStats()
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        live = list(iter_mcp_events(conn, include_bench=False, stats=stats))
        with_bench = list(iter_mcp_events(conn, include_bench=True))
    assert live == []
    assert stats.skipped_bench == 1
    assert any(o.namespace == "sprint_eval_run1" for o in with_bench)
