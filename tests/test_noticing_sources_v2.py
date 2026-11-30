"""Tests for noticing source v2: lifecycle adapter, branch-aware CI keys, MCP refusals, sprint- bench."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys
from pathlib import Path

from menhir.domain.noticing import Outcome, ValueKind
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.noticing_adapters import (
    AdapterStats,
    iter_ci_runs,
    iter_lifecycle_events,
    iter_mcp_events,
)

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
from fetch_ci_noticing_snapshot import extract_job_records

_SECRET = "SENTINEL_LIFECYCLE_DETAILS_SECRET"


def _store_conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)._ensure_ready()
    return sqlite3.connect(db_path)


def _life(conn: sqlite3.Connection, n: int, phase: str, event: str, status: str) -> None:
    conn.execute(
        "INSERT INTO lifecycle_events (recorded_at, phase, event, status, details_json) VALUES (?,?,?,?,?)",
        (f"2026-11-20T10:{n:02d}:00Z", phase, event, status, json.dumps({"msg": _SECRET})),
    )


def test_lifecycle_mapping_and_no_details_leak(tmp_path: Path) -> None:
    rows = [
        ("runtime_init", "new_session", "completed"),  # startup
        ("runtime_init", "new_session", "started"),  # ignored
        ("runtime_init", "preflight", "degraded"),  # preflight_degraded
        ("runtime_init", "preflight", "ok"),  # ignored
        ("circuit_breaker", "closed->open", "opened"),  # breaker_open
        ("circuit_breaker", "open->closed", "closed"),  # not selected
        ("ingest_worker", "add_episode_timeout_wrapper", "completed"),  # OK
        ("ingest_worker", "add_episode_timeout_wrapper", "failed"),  # FAIL + failed
        ("ingest_worker", "add_episode_timeout_wrapper", "timeout"),  # FAIL + timeout
        ("ingest_worker", "add_episode_timeout_wrapper", "started"),  # ignored
        ("ingest_worker", "episode_ready", "completed"),  # OK
        ("ingest_worker", "episode_failed", "failed"),  # FAIL
        ("ingest_worker", "episode_failed", "started"),  # ignored
        ("runtime_init", "startup", "ok"),  # not selected
    ]
    with contextlib.closing(_store_conn(tmp_path)) as conn:
        for i, (p, e, s) in enumerate(rows):
            _life(conn, i, p, e, s)
        conn.commit()
        stats = AdapterStats()
        obs = list(iter_lifecycle_events(conn, stats=stats))

    got = [(o.subject, o.signal, o.kind, o.value) for o in obs]
    assert got == [
        ("runtime/startup", "occurrence", ValueKind.OCCURRENCE, None),
        ("runtime/preflight_degraded", "occurrence", ValueKind.OCCURRENCE, None),
        ("runtime/breaker_open", "occurrence", ValueKind.OCCURRENCE, None),
        ("ingest/add_episode", "outcome", ValueKind.OUTCOME, Outcome.OK),
        ("ingest/add_episode", "outcome", ValueKind.OUTCOME, Outcome.FAIL),
        ("ingest/add_episode", "status", ValueKind.CATEGORY, "failed"),
        ("ingest/add_episode", "outcome", ValueKind.OUTCOME, Outcome.FAIL),
        ("ingest/add_episode", "status", ValueKind.CATEGORY, "timeout"),
        ("ingest/episode", "outcome", ValueKind.OUTCOME, Outcome.OK),
        ("ingest/episode", "outcome", ValueKind.OUTCOME, Outcome.FAIL),
    ]
    assert all(o.namespace == "_deployment" for o in obs)
    assert all(o.evidence_ref[0] == "lifecycle_events" for o in obs)
    assert _SECRET not in repr(obs)


def test_lifecycle_missing_table_yields_nothing() -> None:
    conn = sqlite3.connect(":memory:")
    stats = AdapterStats()
    assert list(iter_lifecycle_events(conn, stats=stats)) == []
    assert "lifecycle_events" in stats.missing_tables


def _ci_rec(**over: object) -> dict:
    rec = {
        "repo": "acme/widgets",
        "workflow": "ci",
        "job": "unit",
        "run_id": "1",
        "job_id": "10",
        "started_at": "2026-11-20T10:00:00Z",
        "completed_at": "2026-11-20T10:01:00Z",
        "duration_ms": 60000,
        "conclusion": "failure",
        "event": "pull_request",
        "branch_kind": "pr",
    }
    rec.update(over)
    return rec


def _write_ci(tmp_path: Path, recs: list[dict]) -> Path:
    path = tmp_path / "ci.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    return path


def test_ci_branch_aware_subjects(tmp_path: Path) -> None:
    path = _write_ci(
        tmp_path,
        [
            _ci_rec(run_id="1", branch_token="aaaa1111"),
            _ci_rec(run_id="2", branch_token="bbbb2222"),
            _ci_rec(run_id="3", branch_token="cccc3333", branch_kind="main", event="push"),
            _ci_rec(run_id="4", branch_kind="pr"),  # old record, no branch_token
        ],
    )
    obs = list(iter_ci_runs(path))
    subjects = {o.subject for o in obs if o.signal == "outcome"}
    assert subjects == {
        "ci/acme_widgets/ci/unit/b/aaaa1111",
        "ci/acme_widgets/ci/unit/b/bbbb2222",
        "ci/acme_widgets/ci/unit",
    }
    main_obs = [o for o in obs if o.evidence_ref[1].startswith("3:")]
    assert {o.subject for o in main_obs} == {"ci/acme_widgets/ci/unit"}


def test_ci_branch_token_is_identifier_shaped(tmp_path: Path) -> None:
    path = _write_ci(tmp_path, [_ci_rec(branch_token="Weird/Token!? with spaces")])
    subject = next(o.subject for o in iter_ci_runs(path))
    token = subject.rsplit("/b/", 1)[1]
    assert re.fullmatch(r"[a-z0-9_.-]+", token)
    assert "/" not in token


def test_ci_rerun_success_emits_flake(tmp_path: Path) -> None:
    path = _write_ci(
        tmp_path,
        [
            _ci_rec(run_id="1", conclusion="success", run_attempt=2, branch_token="aaaa1111"),
            _ci_rec(run_id="2", conclusion="success", run_attempt=1, branch_token="aaaa1111"),
            _ci_rec(run_id="3", conclusion="failure", run_attempt=3, branch_token="aaaa1111"),
        ],
    )
    obs = list(iter_ci_runs(path))
    flakes = [o for o in obs if o.signal == "flake"]
    assert len(flakes) == 1
    assert flakes[0].subject == "ci/acme_widgets/ci/unit/flake"
    assert flakes[0].kind is ValueKind.OCCURRENCE
    assert flakes[0].evidence_ref[1].startswith("1:")
    assert any(o.signal == "outcome" and o.value is Outcome.OK for o in obs)


def test_fetcher_records_branch_token_and_run_attempt() -> None:
    run = {"id": 5, "name": "ci", "event": "pull_request", "head_branch": "feat/x", "run_attempt": 2}
    jobs = [
        {
            "id": 1,
            "name": "unit",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-11-20T10:00:00Z",
            "completed_at": "2026-11-20T10:01:00Z",
        },
        {
            "id": 2,
            "name": "lint",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 3,
            "started_at": "2026-11-20T10:00:00Z",
            "completed_at": "2026-11-20T10:01:00Z",
        },
    ]
    recs = extract_job_records(repo="acme/widgets", run=run, jobs=jobs)
    tokens = [r["branch_token"] for r in recs]
    assert tokens[0] == tokens[1] and re.fullmatch(r"[0-9a-f]{16}", tokens[0])
    assert "feat" not in json.dumps(recs) and "head_branch" not in recs[0]
    assert [r["run_attempt"] for r in recs] == [2, 3]
    assert recs[0]["branch_kind"] == "pr"
    no_attempt = extract_job_records(
        repo="acme/widgets", run={"id": 6, "event": "push", "head_branch": "main"}, jobs=jobs[:1]
    )
    assert no_attempt[0]["run_attempt"] == 1


def _mcp(conn: sqlite3.Connection, started: str, ns: str, success: int, stage: str | None, error: str | None) -> None:
    conn.execute(
        """
        INSERT INTO mcp_events (started_at, completed_at, duration_ms, operation, kind, success,
                                error, stage, namespace)
        VALUES (?, ?, 5, 'some_tool', 'tool', ?, ?, ?, ?)
        """,
        (started, started, success, error, stage, ns),
    )


def test_mcp_refusal_is_not_a_failure(tmp_path: Path) -> None:
    with contextlib.closing(_store_conn(tmp_path)) as conn:
        _mcp(conn, "2026-11-20T10:00:00Z", "archolith", 0, "execute", "McpToolRefusal")
        _mcp(conn, "2026-11-20T10:01:00Z", "archolith", 0, "execute", "RealBoom SENTINEL_TEXT")
        conn.commit()
        obs = list(iter_mcp_events(conn))

    refused = [o for o in obs if o.evidence_ref[1] == "1"]
    assert [o.signal for o in refused] == ["calls"]
    failed = [o for o in obs if o.evidence_ref[1] == "2"]
    assert {o.signal for o in failed} == {"outcome", "error_kind", "calls"}
    assert any(o.value is Outcome.FAIL for o in failed)
    assert "SENTINEL_TEXT" not in repr(obs)
    assert "McpToolRefusal" not in repr(obs)


def test_sprint_dash_namespace_is_bench(tmp_path: Path) -> None:
    ns = "sprint-20261121-menhir_longitudinal"
    with contextlib.closing(_store_conn(tmp_path)) as conn:
        _mcp(conn, "2026-11-20T10:00:00Z", ns, 1, None, None)
        conn.commit()
        stats = AdapterStats()
        assert list(iter_mcp_events(conn, stats=stats)) == []
        assert stats.skipped_bench == 1
        assert list(iter_mcp_events(conn, include_bench=True))


def test_ci_branch_conclusion_is_repeat_only(tmp_path: Path) -> None:
    path = _write_ci(
        tmp_path,
        [
            _ci_rec(run_id="1", branch_token="aaaa1111"),
            _ci_rec(run_id="2", branch_kind="main", event="push"),
        ],
    )
    cats = [o for o in iter_ci_runs(path) if o.signal == "conclusion"]
    branch = [o for o in cats if "/b/" in o.subject]
    main = [o for o in cats if "/b/" not in o.subject]
    assert branch and all(o.context.get("repeat_only") == "1" for o in branch)
    assert main and all("repeat_only" not in o.context for o in main)


def _notice(subject: str, kind: str, evidence: list[tuple[str, str]], value: str = "failure"):
    from datetime import UTC, datetime

    from menhir.domain.noticing import Notice

    at = datetime(2026, 11, 28, tzinfo=UTC)
    return Notice(
        notice_id=f"{subject}|{kind}",
        kind=kind,
        subject=subject,
        signal="conclusion",
        namespace="_deployment",
        detector=kind,
        onset_at=at,
        noticed_at=at,
        observed={"value": value} if kind == "novel" else {"count_7d": 3, "threshold": 3},
        expected={},
        evidence=evidence,
    )


def test_collapse_drops_matrix_siblings_on_same_runs() -> None:
    from menhir.services.noticing_detectors import collapse_shared_ci_evidence

    a = _notice("ci/r/w/dry_run_26", "repeat", [("ci_runs", "1:10"), ("ci_runs", "2:20")])
    b = _notice("ci/r/w/dry_run_24", "repeat", [("ci_runs", "1:11"), ("ci_runs", "2:21")])
    other_runs = _notice("ci/r/w/unit", "repeat", [("ci_runs", "1:12"), ("ci_runs", "3:30")])
    shift = _notice("ci/r/w/lint", "shift_up", [("ci_runs", "1:13"), ("ci_runs", "2:22")])
    non_ci = _notice("tool/x", "repeat", [("mcp_events", "1"), ("mcp_events", "2")])
    out = collapse_shared_ci_evidence([a, b, other_runs, shift, non_ci])
    assert [n.subject for n in out] == ["ci/r/w/dry_run_24", "ci/r/w/unit", "ci/r/w/lint", "tool/x"]
    # Deterministic regardless of input order.
    assert [n.subject for n in collapse_shared_ci_evidence([b, a])] == ["ci/r/w/dry_run_24"]


def test_collapse_keeps_novel_with_different_values() -> None:
    from menhir.services.noticing_detectors import collapse_shared_ci_evidence

    a = _notice("ci/r/w/a", "novel", [("ci_runs", "1:10")], value="failure")
    b = _notice("ci/r/w/b", "novel", [("ci_runs", "1:11")], value="timed_out")
    assert len(collapse_shared_ci_evidence([a, b])) == 2

