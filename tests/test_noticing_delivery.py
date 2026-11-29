"""Offline P3 acceptance tests for shared contextual alert delivery across commands and hooks."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.noticing_store import initialize_noticing_schema
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.noticing_delivery import (
    DeliveryContext,
    deliver_contextual_alerts_sync,
    is_alarm_relevant,
)
from menhir.services.noticing_service import rebuild_noticing_sync


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


FAKE_MENHIR_HOST = "http://menhir-fake.invalid"


def _freeze_delivery_clock(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """Pin the delivery module's wall clock so the 24h staleness bound sees the fixture as fresh."""
    import menhir.services.noticing_delivery as delivery_mod

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(delivery_mod, "datetime", _FrozenDatetime)


class _FakeResponse:
    def __init__(self, body: dict[str, object]) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def _install_fake_menhir_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, db_path: Path, now: datetime
) -> list[str]:
    """Serve the hook's HTTP (noticing deliver + turn evidence) in-process; never use a network.

    Any request to a host other than the fake one fails like a dead network. Returns the list of
    URLs requested.
    """
    import urllib.error
    import urllib.request

    monkeypatch.setenv("MENHIR_TURNS_URL", f"{FAKE_MENHIR_HOST}/api/turn-evidence")
    monkeypatch.delenv("MENHIR_BACKEND_URL", raising=False)
    monkeypatch.delenv("MENHIR_NOTICING_DELIVER_URL", raising=False)
    monkeypatch.delenv("MENHIR_TURN_EVIDENCE_ENABLED", raising=False)
    monkeypatch.delenv("MENHIR_TURN_EVIDENCE_DRY_RUN", raising=False)
    monkeypatch.setenv("MENHIR_TURN_STASH_DIR", str(tmp_path / "stash"))
    monkeypatch.setenv("MENHIR_TURN_HOOK_LOG", str(tmp_path / "hook.log"))
    requested: list[str] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> _FakeResponse:
        url = req.full_url
        requested.append(url)
        if not url.startswith(FAKE_MENHIR_HOST + "/"):
            raise urllib.error.URLError("network access blocked in tests")
        if url.endswith("/api/noticing/deliver"):
            payload = json.loads(req.data.decode("utf-8"))
            ctx = DeliveryContext(
                session_id=payload["session_id"],
                surface=payload["surface"],
                namespace=payload.get("namespace", ""),
                workspace=payload.get("workspace", ""),
                project=payload.get("project", ""),
                repository=payload.get("repository", ""),
                subject=payload.get("subject", ""),
                operation=payload.get("operation", ""),
                query=payload.get("query", ""),
                file_paths=tuple(payload.get("file_paths") or ()),
            )
            alerts = deliver_contextual_alerts_sync(
                ctx, db_path=db_path, noticing_enabled=True, now=now
            )
            return _FakeResponse({"alerts": alerts})
        return _FakeResponse({"turn_id": "t_fake"})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return requested


def _build_ci_slowdown_fixture(tmp_path: Path) -> tuple[Path, Path, datetime]:
    """Create a frozen CI slowdown fixture with known baseline, onset, escalation, and recovery."""
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)

    ci_jsonl = tmp_path / "ci_runs.jsonl"
    base = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    # 40 baseline runs of ~60s spread across 5 days so baseline n_eff is well-warmed.
    for i in range(40):
        ts = base + timedelta(hours=i * 3)
        rows.append(
            {
                "run_id": 1000 + i,
                "job_id": 2000 + i,
                "repo": "ctharvey/menhir",
                "workflow": "CI",
                "job": "pytest (py3.13)",
                "conclusion": "success",
                "started_at": ts.isoformat(),
                "completed_at": (ts + timedelta(seconds=60 + (i % 5))).isoformat(),
                "duration_ms": (60.0 + (i % 5)) * 1000.0,
            }
        )
    # 10 consecutive slow runs (~240s, ~4x baseline) -> triggers shift alarm.
    onset_start = base + timedelta(days=5, hours=6)
    for i in range(10):
        ts = onset_start + timedelta(minutes=i * 5)
        rows.append(
            {
                "run_id": 3000 + i,
                "job_id": 4000 + i,
                "repo": "ctharvey/menhir",
                "workflow": "CI",
                "job": "pytest (py3.13)",
                "conclusion": "success",
                "started_at": ts.isoformat(),
                "completed_at": (ts + timedelta(seconds=240)).isoformat(),
                "duration_ms": 240_000.0,
            }
        )
    _write_jsonl(ci_jsonl, rows)
    now = onset_start + timedelta(hours=1)
    summary = rebuild_noticing_sync(
        db_path=db_path,
        now=now,
        ci_log=ci_jsonl,
    )
    assert summary["notices_total"] >= 1
    return db_path, ci_jsonl, now


def test_relevance_rejects_workspace_only_and_unrelated() -> None:
    subj = "ci/ctharvey_menhir/ci/pytest_py3.13"
    # Shared workspace alone is too broad.
    assert not is_alarm_relevant(
        subj,
        "duration_s",
        DeliveryContext(session_id="s1", surface="recall_context_memories", workspace="archolith"),
    )
    # Unrelated prompt in same repo stays quiet.
    assert not is_alarm_relevant(
        subj,
        "duration_s",
        DeliveryContext(
            session_id="s1",
            surface="prompt_hook",
            project="menhir",
            query="update README badges and release notes",
        ),
    )
    # Related prompt with repo + CI cue matches.
    assert is_alarm_relevant(
        subj,
        "duration_s",
        DeliveryContext(
            session_id="s1",
            surface="prompt_hook",
            project="menhir",
            query="why is the CI pytest job taking so long?",
        ),
    )
    # Hook Center / file path metadata targeting workflow file matches.
    assert is_alarm_relevant(
        subj,
        "duration_s",
        DeliveryContext(
            session_id="s1",
            surface="prompt_hook",
            project="menhir",
            file_paths=(".github/workflows/ci.yml",),
        ),
    )


def test_cross_surface_dedup_escalation_recovery_and_scoping(tmp_path: Path) -> None:
    db_path, ci_jsonl, now = _build_ci_slowdown_fixture(tmp_path)

    # Disabled stays quiet.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-disabled",
                surface="build_context",
                query="menhir CI pytest slowdown",
            ),
            db_path=db_path,
            noticing_enabled=False,
            now=now,
        )
        == []
    )

    # Pinned caller in another namespace never sees _deployment CI alarms.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-pinned",
                surface="build_context",
                namespace="other_silo",
                caller_pinned_namespace="other_silo",
                query="menhir CI pytest slowdown",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=now,
        )
        == []
    )

    # Session A: command surface delivers first; subsequent prompt hook stays quiet.
    sess_a_cmd = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-a",
            surface="build_context",
            namespace="menhir",
            query="check CI pytest duration",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now,
    )
    assert len(sess_a_cmd) == 1
    assert sess_a_cmd[0]["alert_type"] == "active"
    assert "get_noticing_status" in sess_a_cmd[0]["text"]

    sess_a_hook = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-a",
            surface="prompt_hook",
            project="menhir",
            query="run pytest in CI",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now + timedelta(minutes=5),
    )
    assert sess_a_hook == []

    # Session B: prompt hook delivers first; subsequent command stays quiet.
    sess_b_hook = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-b",
            surface="prompt_hook",
            project="menhir",
            file_paths=(".github/workflows/ci.yml",),
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now,
    )
    assert len(sess_b_hook) == 1
    assert sess_b_hook[0]["alert_type"] == "active"

    sess_b_cmd = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-b",
            surface="recall_context_memories",
            namespace="menhir",
            workspace="archolith",
            query="CI pytest",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now + timedelta(minutes=5),
    )
    assert sess_b_cmd == []

    # Material escalation (>= 2x magnitude) resurfaces once in Session A.
    with contextlib.closing(connect_telemetry_db(db_path)) as conn:
        initialize_noticing_schema(conn)
        conn.execute(
            "UPDATE noticing_state SET magnitude = magnitude * 2.5 WHERE state = 'ALERTED'"
        )
        conn.commit()

    sess_a_esc = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-a",
            surface="build_context",
            namespace="menhir",
            query="CI pytest still slow",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now + timedelta(minutes=10),
    )
    assert len(sess_a_esc) == 1
    assert sess_a_esc[0]["alert_type"] == "escalated"
    assert "NOTICING ESCALATION" in sess_a_esc[0]["text"]

    # Immediate repeat stays quiet.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-a",
                surface="build_context",
                namespace="menhir",
                query="CI pytest still slow",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=now + timedelta(minutes=11),
        )
        == []
    )

    # Recovery: append normal 60s runs spanning >= 6 distinct hour windows (clearing counts hour
    # windows, not observations) and rebuild so a `cleared` notice is persisted.
    existing = [json.loads(line) for line in ci_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    rec_start = now + timedelta(hours=2)
    for i in range(12):
        ts = rec_start + timedelta(minutes=i * 40)
        existing.append(
            {
                "run_id": 5000 + i,
                "job_id": 6000 + i,
                "repo": "ctharvey/menhir",
                "workflow": "CI",
                "job": "pytest (py3.13)",
                "conclusion": "success",
                "started_at": ts.isoformat(),
                "completed_at": (ts + timedelta(seconds=61)).isoformat(),
                "duration_ms": 61_000.0,
            }
        )
    _write_jsonl(ci_jsonl, existing)
    after_rec = rec_start + timedelta(hours=9)
    rebuild_noticing_sync(
        db_path=db_path,
        now=after_rec,
        ci_log=ci_jsonl,
    )

    # Unrelated turn in Session A does NOT swallow the pending recovery update.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-a",
                surface="prompt_hook",
                project="menhir",
                query="fix typo in README",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=after_rec + timedelta(minutes=1),
        )
        == []
    )

    # Next related turn in Session A receives ONE recovery update.
    sess_a_rec = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-a",
            surface="prompt_hook",
            project="menhir",
            query="check CI pytest",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=after_rec + timedelta(minutes=2),
    )
    assert len(sess_a_rec) == 1
    assert sess_a_rec[0]["alert_type"] == "recovered"
    assert "NOTICING RECOVERY" in sess_a_rec[0]["text"]

    # Subsequent calls in Session A stay quiet.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-a",
                surface="build_context",
                namespace="menhir",
                query="check CI pytest",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=after_rec + timedelta(minutes=3),
        )
        == []
    )

    # Brand new Session C never saw the incident -> stays quiet after recovery.
    assert (
        deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-c",
                surface="build_context",
                namespace="menhir",
                query="check CI pytest",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=after_rec + timedelta(minutes=4),
        )
        == []
    )


def test_fail_open_on_corrupt_db(tmp_path: Path) -> None:
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a valid sqlite database")
    alerts = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-corrupt",
            surface="build_context",
            namespace="menhir",
            query="CI pytest slowdown",
        ),
        db_path=bad_db,
        noticing_enabled=True,
    )
    assert alerts == []


@pytest.mark.asyncio
async def test_build_context_and_prompt_hook_e2e_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _ci_jsonl, fixture_now = _build_ci_slowdown_fixture(tmp_path)
    monkeypatch.setenv("MENHIR_NOTICING_ENABLED", "true")
    monkeypatch.setattr(
        "menhir.services.noticing_delivery.default_telemetry_db_path",
        lambda: db_path,
    )
    _freeze_delivery_clock(monkeypatch, fixture_now)
    _install_fake_menhir_http(monkeypatch, tmp_path, db_path, fixture_now)

    # Surface 1: BuildContextTool delivers alert on first entry for session-e2e-1.
    from types import SimpleNamespace

    from menhir.mcp.tools.recall.build_context import BuildContextTool

    tool = BuildContextTool()
    fake_backend = AsyncMock()
    fake_backend.build_context.return_value = {
        "context": "Recalled memory body",
        "memory_count": 1,
        "token_estimate": 42,
        "estimation_mode": "chars",
        "truncated": False,
    }
    monkeypatch.setattr(tool, "get_backend", lambda: fake_backend)
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.build_context.get_mcp_session",
        lambda: SimpleNamespace(session_id="mcp-default-constant"),
    )
    monkeypatch.setattr("menhir.mcp.formatters.session_start_warning_lines", AsyncMock(return_value=[]))

    out1 = await tool.endpoint(
        query="investigate menhir CI pytest slowdown",
        session_id="sess-e2e-1",
        namespace="menhir",
    )
    assert "NOTICING ALERT" in out1
    assert "get_noticing_status" in out1

    # Surface 2: Prompt hook in SAME session-e2e-1 stays quiet!
    hooks_dir = str(Path(__file__).resolve().parents[1] / "scripts" / "hooks")
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import menhir_turn_evidence_common as hook_common

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "sess-e2e-1",
                    "prompt": "why is menhir CI pytest slow?",
                    "cwd": "C:/repos/menhir",
                    "hook_event_name": "UserPromptSubmit",
                }
            )
        ),
    )
    rc1 = hook_common.run_cli(
        [],
        source_kind="test",
        source_client="claude_code",
        hook_version="1.0",
        triage_version="1.0",
        git_fn=lambda args, cwd: "C:/repos/menhir" if "--show-toplevel" in args else None,
    )
    assert rc1 == 0
    assert capsys.readouterr().out.strip() == ""

    # Surface 2: Prompt hook in NEW session-e2e-2 emits hookSpecificOutput.additionalContext!
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "sess-e2e-2",
                    "prompt": "why is menhir CI pytest slow?",
                    "cwd": "C:/repos/menhir",
                    "hook_event_name": "UserPromptSubmit",
                }
            )
        ),
    )
    rc2 = hook_common.run_cli(
        [],
        source_kind="test",
        source_client="claude_code",
        hook_version="1.0",
        triage_version="1.0",
        git_fn=lambda args, cwd: "C:/repos/menhir" if "--show-toplevel" in args else None,
    )
    assert rc2 == 0
    hook_out = json.loads(capsys.readouterr().out)
    assert hook_out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "NOTICING ALERT" in hook_out["hookSpecificOutput"]["additionalContext"]
    assert "Noticing session: sess-e2e-2" in hook_out["hookSpecificOutput"]["additionalContext"]

    # Surface 1: BuildContextTool in SAME session-e2e-2 now stays quiet!
    out2 = await tool.endpoint(
        query="investigate menhir CI pytest slowdown",
        session_id="sess-e2e-2",
        namespace="menhir",
    )
    assert "NOTICING ALERT" not in out2


@pytest.mark.asyncio
async def test_recall_context_memories_workspace_only_quiet_and_relevant_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, _ci_jsonl, fixture_now = _build_ci_slowdown_fixture(tmp_path)
    monkeypatch.setenv("MENHIR_NOTICING_ENABLED", "true")
    monkeypatch.setattr(
        "menhir.services.noticing_delivery.default_telemetry_db_path",
        lambda: db_path,
    )
    _freeze_delivery_clock(monkeypatch, fixture_now)

    from menhir.mcp.tools.recall.recall_context_memories import (
        RecallContextMemoriesTool,
    )

    tool = RecallContextMemoriesTool()
    fake_backend = AsyncMock()
    fake_backend.fetch_flagged_memory_bootstrap_version.return_value = "v1"
    fake_backend.recall.return_value = {"results": []}
    fake_backend.fetch_recent_memories.return_value = []
    fake_backend.list_todos.return_value = []
    monkeypatch.setattr(tool, "get_backend", lambda: fake_backend)
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.recall_context_memories._has_recent_flagged_bootstrap_read",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.recall_context_memories.session_start_warning_lines",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.recall_context_memories.namespace_note",
        AsyncMock(return_value=None),
    )

    # Workspace alone with no query -> stays quiet (no noticing_alerts key).
    res_quiet = json.loads(
        await tool.endpoint(
            reader_id="reader-rcm-1",
            session_id="sess-rcm-1",
            workspace="archolith",
            query="",
            recent_limit=0,
        )
    )
    assert "noticing_alerts" not in res_quiet

    # Relevant query -> surfaces noticing_alerts once.
    res_alert = json.loads(
        await tool.endpoint(
            reader_id="reader-rcm-1",
            session_id="sess-rcm-1",
            workspace="archolith",
            namespace="menhir",
            query="CI pytest duration",
            recent_limit=0,
        )
    )
    assert len(res_alert["noticing_alerts"]) == 1
    assert "NOTICING ALERT" in res_alert["noticing_alerts"][0]

    # Repeat in same session -> quiet.
    res_repeat = json.loads(
        await tool.endpoint(
            reader_id="reader-rcm-1",
            session_id="sess-rcm-1",
            workspace="archolith",
            namespace="menhir",
            query="CI pytest duration",
            recent_limit=0,
        )
    )
    assert "noticing_alerts" not in res_repeat


def test_simultaneous_calls_emit_alert_at_most_once(tmp_path: Path) -> None:
    """Two simultaneous deliveries for the same session must not both emit the same alert."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    db_path, _ci_jsonl, now = _build_ci_slowdown_fixture(tmp_path)
    barrier = threading.Barrier(2)

    def _worker(surface: str) -> list[dict[str, object]]:
        barrier.wait(timeout=5.0)
        return deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-race-1",
                surface=surface,
                namespace="menhir",
                query="CI pytest slowdown",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=now,
            lock_timeout_s=1.0,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "build_context")
        f2 = pool.submit(_worker, "prompt_hook")
        r1, r2 = f1.result(), f2.result()

    assert len(r1) + len(r2) == 1


def test_expired_incident_never_emits_older_cleared_notice(tmp_path: Path) -> None:
    """An expired incident must stay silent even when an older cleared notice exists for the same key."""
    db_path, _ci_jsonl, now = _build_ci_slowdown_fixture(tmp_path)

    # Deliver the active alarm (incident #2) in sess-expire.
    active = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-expire",
            surface="build_context",
            namespace="menhir",
            query="CI pytest slowdown",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now,
    )
    assert len(active) == 1
    row_ns = active[0]["namespace"]
    row_subj = active[0]["subject"]
    row_sig = active[0]["signal"]
    row_det = active[0]["detector"]
    state_key = active[0]["state_key"]

    # Insert an older cleared notice from 4 days earlier AND remove the active state (simulating expiry).
    older_onset = (now - timedelta(days=4, hours=2)).isoformat()
    older_noticed = (now - timedelta(days=4)).isoformat()
    with contextlib.closing(connect_telemetry_db(db_path)) as conn:
        initialize_noticing_schema(conn)
        conn.execute(
            """
            INSERT INTO noticing_notices (
                notice_id, namespace, subject, signal, detector, kind,
                onset_at, noticed_at, observed_json, expected_json,
                evidence_json, after_event, state, promoted_episode_uuid, promoted_at
            ) VALUES (?, ?, ?, ?, ?, 'cleared', ?, ?, '{}', '{}', '[]', NULL, 'OPEN', NULL, NULL)
            """,
            ("old_cleared_4d", row_ns, row_subj, row_sig, row_det, older_onset, older_noticed),
        )
        conn.execute("DELETE FROM noticing_state WHERE key = ?", (state_key,))
        conn.commit()

    # Must NOT emit the 4-day-old recovery; must expire silently.
    after_expire = deliver_contextual_alerts_sync(
        DeliveryContext(
            session_id="sess-expire",
            surface="build_context",
            namespace="menhir",
            query="CI pytest slowdown",
        ),
        db_path=db_path,
        noticing_enabled=True,
        now=now + timedelta(hours=1),
    )
    assert after_expire == []


def test_locked_db_fails_open_within_short_lock_budget(tmp_path: Path) -> None:
    """A held SQLite write lock must fail open promptly instead of stalling for 5.5s."""
    import sqlite3
    import time

    db_path, _ci_jsonl, now = _build_ci_slowdown_fixture(tmp_path)
    blocker = sqlite3.connect(db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic()
        alerts = deliver_contextual_alerts_sync(
            DeliveryContext(
                session_id="sess-locked",
                surface="prompt_hook",
                namespace="menhir",
                query="CI pytest slowdown",
            ),
            db_path=db_path,
            noticing_enabled=True,
            now=now,
            lock_timeout_s=0.15,
        )
        elapsed = time.monotonic() - t0
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    assert alerts == []
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_concurrent_conversations_never_hijack_each_others_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two concurrent conversations in the same namespace keep isolated delivery identities,
    and an unreachable non-loopback backend fails open without reading local SQLite."""
    db_path, _ci_jsonl, fixture_now = _build_ci_slowdown_fixture(tmp_path)
    monkeypatch.setenv("MENHIR_NOTICING_ENABLED", "true")
    monkeypatch.delenv("MENHIR_SESSION_ID", raising=False)
    monkeypatch.setattr(
        "menhir.services.noticing_delivery.default_telemetry_db_path",
        lambda: db_path,
    )
    _freeze_delivery_clock(monkeypatch, fixture_now)
    _install_fake_menhir_http(monkeypatch, tmp_path, db_path, fixture_now)

    hooks_dir = str(Path(__file__).resolve().parents[1] / "scripts" / "hooks")
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import menhir_turn_evidence_common as hook_common

    # Remote backend unreachable -> non-loopback must fail open without touching local SQLite.
    monkeypatch.setenv("MENHIR_NOTICING_DELIVER_URL", "https://remote-menhir.invalid/api/noticing/deliver")
    real_post = hook_common._post_noticing_deliver
    remote_calls: list[str] = []

    def _unreachable(payload: dict, *, url: str, timeout: float = 0.4) -> None:
        remote_calls.append(url)
        return None

    monkeypatch.setattr(hook_common, "_post_noticing_deliver", _unreachable)
    remote_ctx = hook_common.collect_hook_noticing_context(
        {
            "session_id": "host-conv-remote",
            "prompt": "why is menhir CI pytest slow?",
            "cwd": "C:/repos/menhir",
        },
        git_fn=lambda args, cwd: "C:/repos/menhir" if "--show-toplevel" in args else None,
        noticing_enabled=True,
    )
    assert remote_ctx is None
    assert remote_calls == ["https://remote-menhir.invalid/api/noticing/deliver"]

    # Conversation B's prompt hook delivers in `menhir`.
    monkeypatch.delenv("MENHIR_NOTICING_DELIVER_URL", raising=False)
    monkeypatch.setattr(hook_common, "_post_noticing_deliver", real_post)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "conv-B",
                    "prompt": "why is menhir CI pytest slow?",
                    "cwd": "C:/repos/menhir",
                    "hook_event_name": "UserPromptSubmit",
                }
            )
        ),
    )
    rc = hook_common.run_cli(
        [],
        source_kind="test",
        source_client="claude_code",
        hook_version="1.0",
        triage_version="1.0",
        git_fn=lambda args, cwd: "C:/repos/menhir" if "--show-toplevel" in args else None,
    )
    assert rc == 0
    hook_out = json.loads(capsys.readouterr().out)
    assert "NOTICING ALERT" in hook_out["hookSpecificOutput"]["additionalContext"]

    from types import SimpleNamespace

    from menhir.mcp.tools.recall.build_context import BuildContextTool

    tool = BuildContextTool()
    fake_backend = AsyncMock()
    fake_backend.build_context.return_value = {
        "context": "Recalled memory body",
        "memory_count": 1,
        "token_estimate": 42,
        "estimation_mode": "chars",
        "truncated": False,
    }
    monkeypatch.setattr(tool, "get_backend", lambda: fake_backend)
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.build_context.get_mcp_session",
        lambda: SimpleNamespace(session_id="mcp-default-constant"),
    )
    monkeypatch.setattr("menhir.mcp.formatters.session_start_warning_lines", AsyncMock(return_value=[]))

    # Conversation A in the SAME namespace still receives its own alert (NOT hijacked by conv-B!).
    out_a = await tool.endpoint(
        query="investigate menhir CI pytest slowdown",
        session_id="conv-A",
        namespace="menhir",
    )
    assert "NOTICING ALERT" in out_a

    # Conversation B calling build_context with its own ID stays quiet (deduped with B's hook).
    out_b = await tool.endpoint(
        query="investigate menhir CI pytest slowdown",
        session_id="conv-B",
        namespace="menhir",
    )
    assert "NOTICING ALERT" not in out_b

    # Unscoped command with NO session_id never resolves to conv-B (stays quiet rather than hijacking).
    out_none = await tool.endpoint(
        query="investigate menhir CI pytest slowdown",
        namespace="other_ns",
    )
    assert "NOTICING ALERT" not in out_none
