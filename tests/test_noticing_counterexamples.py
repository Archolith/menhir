"""Counterexample tests for the PR #1100 noticing remediation contract (C1-C8).

Each test simulates a concrete dangerous interleaving or edge case (two namespaces that
differ only by case or separator, a clock that keeps moving over unchanged data, a hook
whose server answers 401, a lease lost before COMMIT, ...) against the real SQLite tables.
Offline only: sqlite temp files, fakes, no Neo4j, no LLM, no network (urlopen is faked).

The promotion state machine (contract C3) lives in
``test_noticing_counterexamples_promotion.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from menhir.api.routes import noticing_deliver, noticing_status
from menhir.domain.noticing import Notice, Observation, ValueKind
from menhir.infrastructure.telemetry.noticing_store import (
    CURRENT_FOLD_VERSION,
    BaselineRecord,
    StateRecord,
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp.service_access import bind_request_tier, reset_request_tier
from menhir.services.maintenance_scheduler import MaintenanceScheduler
from menhir.services.noticing_adapters import AdapterStats, iter_ci_runs
from menhir.services.noticing_delivery import (
    DeliveryContext,
    deliver_contextual_alerts_sync,
    resolve_delivery_session_id,
)
from menhir.services.noticing_detectors import NoticingEngine
from menhir.services.noticing_promotion import promote_open_notices
from menhir.services.noticing_service import rebuild_noticing_sync
from menhir.services.noticing_status import get_noticing_status_sync

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
_NOTICING_TABLES = (
    "noticing_baselines",
    "noticing_state",
    "noticing_notices",
    "noticing_digests",
    "noticing_deliveries",
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _new_db(tmp_path: Path, name: str = "telemetry.db") -> Path:
    db = tmp_path / name
    McpTelemetryStore(db_path=db)._ensure_ready()
    return db


def _insert_mcp(
    conn: sqlite3.Connection,
    ns: str | None,
    ts: datetime,
    *,
    op: str = "recall_memories",
    dur: int = 120,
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


def _table_rows(db: Path, table: str, where: str = "") -> list[str]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        try:
            rows = conn.execute(f"SELECT * FROM {table} {where}").fetchall()
        except sqlite3.OperationalError:
            return []
    return sorted(repr(r) for r in rows)


def _all_noticing_rows(db: Path) -> dict[str, list[str]]:
    return {t: _table_rows(db, t) for t in _NOTICING_TABLES}


def _notice_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _persist_alarms(
    db: Path,
    alarms: list[dict[str, Any]],
    *,
    fold_version: int = CURRENT_FOLD_VERSION,
    anchor: datetime = NOW,
) -> None:
    """Persist ALERTED states (plus baseline and OPEN notice) for hand-built alarms.

    Each alarm dict: ns, subject, age_h (age of the latest evidence relative to NOW),
    magnitude (optional), signal (optional), state (optional).
    """
    baselines: list[BaselineRecord] = []
    states: list[StateRecord] = []
    notices: list[Notice] = []
    for a in alarms:
        ns, subject = a["ns"], a["subject"]
        signal = a.get("signal", "duration_ms")
        seen = anchor - timedelta(hours=float(a.get("age_h", 1.0)))
        onset = seen - timedelta(minutes=30)
        nid = _notice_id(ns, subject, signal, str(fold_version))
        baselines.append(
            BaselineRecord(
                namespace=ns,
                subject=subject,
                signal=signal,
                kind="number",
                normal={"median": 100.0, "spread": 10.0},
                n_eff=30.0,
                first_seen_at=(seen - timedelta(days=3)).isoformat(),
                last_seen_at=seen.isoformat(),
                built_at=seen.isoformat(),
                source_cutoff={},
                fold_version=fold_version,
            )
        )
        states.append(
            StateRecord(
                key=f"{ns}|{subject}|{signal}|shift|shift_up",
                state=a.get("state", "ALERTED"),
                alert_key="shift_up",
                onset_at=onset.isoformat(),
                last_notice_id=nid,
                last_notice_at=seen.isoformat(),
                magnitude=float(a.get("magnitude", 4.0)),
                fold_version=fold_version,
            )
        )
        notices.append(
            Notice(
                notice_id=nid,
                kind="shift_up",
                subject=subject,
                signal=signal,
                namespace=ns,
                detector="shift",
                onset_at=onset,
                noticed_at=seen,
                observed={"median": 900.0, "n": 3},
                expected={"median": 100.0, "spread": 10.0},
                evidence=[("mcp_events", "10"), ("mcp_events", "11")],
            )
        )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn,
            baselines=baselines,
            states=states,
            notices=notices,
            fold_version=fold_version,
        )


def _ctx(session: str, **kw: Any) -> DeliveryContext:
    kw.setdefault("surface", "build_context")
    return DeliveryContext(session_id=session, **kw)


def _ci_row(job: str, ts: datetime, secs: float, run_id: Any, job_id: Any) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "job_id": job_id,
        "repo": "ctharvey/menhir",
        "workflow": "CI",
        "job": job,
        "conclusion": "success",
        "started_at": ts.isoformat(),
        "completed_at": (ts + timedelta(seconds=secs)).isoformat(),
        "duration_ms": secs * 1000.0,
    }


def _write_ci(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


_CI_BASE = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
_PYTEST_ONSET = _CI_BASE + timedelta(days=5, hours=6)


def _ci_history_rows(*, resolved: bool, slow_run_id: Any = None) -> list[dict[str, Any]]:
    """Two CI jobs with 5 days of normal runs; pytest then has a 10-run slowdown incident.

    With ``resolved`` the incident is followed by hourly normal runs so it is already
    cleared long before the first rebuild; otherwise it is still open at the first rebuild.
    """
    rows: list[dict[str, Any]] = []
    rid = 1000
    for job in ("pytest", "lint"):
        for i in range(40):
            rows.append(_ci_row(job, _CI_BASE + timedelta(hours=i * 3), 60 + (i % 5), rid, rid + 1))
            rid += 2
    for i in range(10):
        run_id = f"{slow_run_id}:{i}" if slow_run_id else rid
        job_id = f"bob@example.com:{i}" if slow_run_id else rid + 1
        rows.append(_ci_row("pytest", _PYTEST_ONSET + timedelta(minutes=i * 5), 240, run_id, job_id))
        rid += 2
    if resolved:
        for i in range(10):
            rows.append(_ci_row("pytest", _PYTEST_ONSET + timedelta(hours=1 + i), 61, rid, rid + 1))
            rid += 2
    return rows


def _duplicate_incident_rows(db: Path) -> list[tuple[Any, ...]]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            """
            SELECT namespace, subject, signal, detector, kind, onset_at, COUNT(*)
            FROM noticing_notices
            GROUP BY namespace, subject, signal, detector, kind, onset_at
            HAVING COUNT(*) > 1
            """
        ).fetchall()


# ---------------------------------------------------------------------------
# 1. Namespace identity (C1)
# ---------------------------------------------------------------------------

_NAMESPACES = ["my-project", "Team-B", "team-a", "team_a", "tenant_1", "tenant_2"]


def test_namespace_identity_status_never_merges_or_leaks(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        for ns in _NAMESPACES:
            for k in range(4):
                _insert_mcp(conn, ns, NOW - timedelta(days=2) + timedelta(hours=k))
        # NULL / empty -> "default"; reserved and malformed raw values are skipped, not normalized.
        _insert_mcp(conn, None, NOW - timedelta(days=2))
        _insert_mcp(conn, "", NOW - timedelta(days=2, hours=-1))
        _insert_mcp(conn, "_deployment", NOW - timedelta(days=2))
        _insert_mcp(conn, "bad ns!", NOW - timedelta(days=2))
        conn.commit()

    rebuild_noticing_sync(db, ci_log=None, test_log=None, now=NOW)

    with contextlib.closing(sqlite3.connect(db)) as conn:
        stored = {r[0] for r in conn.execute("SELECT DISTINCT namespace FROM noticing_baselines")}
        # An open alarm in every namespace plus one deployment-wide alarm on the same subject.
        for ns in [*_NAMESPACES, "_deployment"]:
            conn.execute(
                "INSERT INTO noticing_state (key, state, alert_key, onset_at, last_notice_id, "
                "last_notice_at, magnitude, fold_version) VALUES (?, 'ALERTED', 'shift_up', ?, ?, ?, 3.0, ?)",
                (
                    f"{ns}|tool/recall_memories|duration_ms|shift|shift_up",
                    NOW.isoformat(),
                    _notice_id("st", ns),
                    NOW.isoformat(),
                    CURRENT_FOLD_VERSION,
                ),
            )
        conn.commit()
        per_ns_count = {
            ns: conn.execute(
                "SELECT COUNT(*) FROM noticing_baselines WHERE namespace = ?", (ns,)
            ).fetchone()[0]
            for ns in _NAMESPACES
        }

    # Raw identity: exactly the recorded names (plus "default"), nothing merged or invented.
    assert stored == {*_NAMESPACES, "default"}
    assert all(c > 0 for c in per_ns_count.values())

    for ns in _NAMESPACES:
        status = get_noticing_status_sync(
            db, caller_pinned_namespace=ns, noticing_enabled=True, now=NOW
        )
        assert status["baselines"], f"pinned {ns} sees nothing"
        assert {b["namespace"] for b in status["baselines"]} == {ns}
        assert len(status["baselines"]) == per_ns_count[ns]
        assert {a["namespace"] for a in status["open_alarms"]} == {ns}
        assert all(c["namespace"] == ns for c in status["recently_cleared"])
        # A pinned caller asking for another namespace still only gets its own pin.
        other = "tenant_2" if ns != "tenant_2" else "tenant_1"
        asked = get_noticing_status_sync(
            db, namespace=other, caller_pinned_namespace=ns, noticing_enabled=True, now=NOW
        )
        assert {b["namespace"] for b in asked["baselines"]} == {ns}

    # A client pinned literally to the reserved pseudo-namespace sees nothing at all.
    reserved = get_noticing_status_sync(
        db, caller_pinned_namespace="_deployment", noticing_enabled=True, now=NOW
    )
    assert reserved["baselines"] == []
    assert reserved["open_alarms"] == []


def test_namespace_identity_delivery_scoping_exact_equality(tmp_path: Path) -> None:
    db = tmp_path / "alarms.db"
    alarms = [
        {"ns": ns, "subject": "tool/recall_memories", "age_h": 1.0} for ns in _NAMESPACES
    ] + [{"ns": "_deployment", "subject": "tool/recall_memories", "age_h": 1.0}]
    _persist_alarms(db, alarms)

    for i, ns in enumerate(_NAMESPACES):
        alerts = deliver_contextual_alerts_sync(
            _ctx(
                f"sess-pin-{i}",
                namespace=ns,
                caller_pinned_namespace=ns,
                operation="recall_memories",
            ),
            db_path=db,
            noticing_enabled=True,
            now=NOW,
        )
        assert [a["namespace"] for a in alerts] == [ns], f"pinned {ns} got {alerts!r}"

    # A pin that is not an exact stored namespace never matches a near-miss spelling.
    for i, pin in enumerate(["Team-A", "my_project", "tenant_", "TENANT_1"]):
        assert (
            deliver_contextual_alerts_sync(
                _ctx(f"sess-near-{i}", caller_pinned_namespace=pin, operation="recall_memories"),
                db_path=db,
                noticing_enabled=True,
                now=NOW,
            )
            == []
        )

    # Pinned literally to the pseudo-namespace: deployment-wide rows are still hidden.
    assert (
        deliver_contextual_alerts_sync(
            _ctx("sess-dep", caller_pinned_namespace="_deployment", operation="recall_memories"),
            db_path=db,
            noticing_enabled=True,
            now=NOW,
        )
        == []
    )


# ---------------------------------------------------------------------------
# 2. Rebuild idempotence (B4)
# ---------------------------------------------------------------------------


def test_rebuild_with_moving_clock_and_no_new_rows_inserts_nothing(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    ci = tmp_path / "ci.jsonl"
    _write_ci(ci, _ci_history_rows(resolved=True))
    t0 = _PYTEST_ONSET + timedelta(hours=12)

    first = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0)
    assert first["notices_inserted"] >= 1  # the incident and its recovery
    with contextlib.closing(sqlite3.connect(db)) as conn:
        state0 = conn.execute(
            "SELECT key, state, onset_at, last_notice_id FROM noticing_state ORDER BY key"
        ).fetchall()
        notices0 = conn.execute("SELECT notice_id FROM noticing_notices ORDER BY 1").fetchall()
    assert state0, "noticing_state must be non-empty after a rebuild with data"

    for hours in (7, 13, 25):
        res = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0 + timedelta(hours=hours))
        assert res["notices_inserted"] == 0, f"+{hours}h re-inserted notices"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            state = conn.execute(
                "SELECT key, state, onset_at, last_notice_id FROM noticing_state ORDER BY key"
            ).fetchall()
            notices = conn.execute("SELECT notice_id FROM noticing_notices ORDER BY 1").fetchall()
        assert state, f"noticing_state emptied at +{hours}h"
        assert state == state0
        assert notices == notices0
    assert _duplicate_incident_rows(db) == []


def test_open_incident_rerun_never_reinserts_same_incident_transition(tmp_path: Path) -> None:
    """An alarm still open at the first rebuild: each (incident, kind) is stored at most once.

    A moving ``now`` over unchanged data may legitimately emit the idle ``cleared`` once, but
    must never emit a second ``cleared`` (or any other kind) for the same incident.
    """
    db = _new_db(tmp_path)
    ci = tmp_path / "ci.jsonl"
    _write_ci(ci, _ci_history_rows(resolved=False))
    t0 = _PYTEST_ONSET + timedelta(hours=1)

    rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0)
    for hours in (7, 13, 25, 49):
        rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0 + timedelta(hours=hours))

    assert _duplicate_incident_rows(db) == []
    with contextlib.closing(sqlite3.connect(db)) as conn:
        kinds = [
            r[0]
            for r in conn.execute(
                "SELECT kind FROM noticing_notices WHERE subject LIKE 'ci/%pytest' ORDER BY noticed_at"
            ).fetchall()
        ]
    assert kinds.count("shift_up") == 1
    assert kinds.count("cleared") <= 1


def test_fresh_incident_after_idle_reruns_inserted_exactly_once(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    ci = tmp_path / "ci.jsonl"
    rows = _ci_history_rows(resolved=True)
    _write_ci(ci, rows)
    t0 = _PYTEST_ONSET + timedelta(hours=12)
    rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0)
    for hours in (7, 13, 25):
        rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0 + timedelta(hours=hours))

    # A fresh incident on the other job, strictly after the last rebuild.
    onset2 = t0 + timedelta(hours=26)
    rid = 90_000
    for i in range(10):
        rows.append(_ci_row("lint", onset2 + timedelta(minutes=i * 5), 240, rid, rid + 1))
        rid += 2
    _write_ci(ci, rows)
    t2 = onset2 + timedelta(hours=1)

    def lint_shift_count() -> int:
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM noticing_notices WHERE subject LIKE 'ci/%lint' AND kind = 'shift_up'"
            ).fetchone()[0]

    assert lint_shift_count() == 0
    res = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t2)
    assert res["notices_inserted"] >= 1
    assert lint_shift_count() == 1
    again = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t2)
    assert again["notices_inserted"] == 0
    later = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t2 + timedelta(minutes=30))
    assert later["notices_inserted"] == 0
    assert lint_shift_count() == 1
    assert _duplicate_incident_rows(db) == []


# ---------------------------------------------------------------------------
# 3. Volume-independent rate (B5)
# ---------------------------------------------------------------------------


def _stream_calls(
    engine: NoticingEngine,
    *,
    rate_per_hour: int,
    hours: int,
    burst_hour: int | None = None,
    burst_factor: int = 10,
) -> list[Notice]:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    notices: list[Notice] = []
    n = 0
    for h in range(hours):
        count = rate_per_hour * (burst_factor if h == burst_hour else 1)
        step = 3600.0 / count
        for i in range(count):
            at = start + timedelta(hours=h, seconds=i * step + 0.5)
            notices.extend(
                engine.step(
                    Observation(
                        subject="tool/recall_memories",
                        signal="calls",
                        kind=ValueKind.OCCURRENCE,
                        value=None,
                        at=at,
                        namespace="tenant_1",
                        context={},
                        evidence_ref=("mcp_events", str(n)),
                    )
                )
            )
            n += 1
    notices.extend(engine.finish(start + timedelta(hours=hours)))
    return notices


def _rate_alarms(notices: list[Notice]) -> list[tuple[str, str]]:
    return [
        (n.kind, n.detector)
        for n in notices
        if n.kind in {"rate_up", "stopped", "adapted"} or n.detector in {"burst", "stopped"}
    ]


def test_steady_60_per_hour_stream_raises_no_rate_notice_for_14_days() -> None:
    notices = _stream_calls(NoticingEngine(detector_mode="shift"), rate_per_hour=60, hours=14 * 24)
    assert _rate_alarms(notices) == []


@pytest.mark.timeout(180)
def test_steady_1000_per_hour_stream_raises_no_rate_notice() -> None:
    # 4 days (96 active hours, ~96k events) keeps the run bounded while still far beyond the
    # 2000-event history cap that made a busy stream look like a permanent burst.
    notices = _stream_calls(NoticingEngine(detector_mode="shift"), rate_per_hour=1000, hours=4 * 24)
    assert _rate_alarms(notices) == []


def test_ten_fold_burst_on_a_60_per_hour_stream_still_fires() -> None:
    hours = 14 * 24
    notices = _stream_calls(
        NoticingEngine(detector_mode="shift"),
        rate_per_hour=60,
        hours=hours,
        burst_hour=hours - 2,
    )
    bursts = [n for n in notices if n.detector == "burst" and n.kind == "rate_up"]
    assert len(bursts) == 1
    assert bursts[0].namespace == "tenant_1"
    assert bursts[0].subject == "tool/recall_memories"


# ---------------------------------------------------------------------------
# 4. Hook fail-closed (C7)
# ---------------------------------------------------------------------------

_HOOKS_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "hooks")
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)
import menhir_turn_evidence_common as hook_common  # noqa: E402

_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _hook_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    local_db = tmp_path / "must_not_exist" / "mcp_telemetry.db"
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(local_db))
    monkeypatch.setenv("MENHIR_NOTICING_DELIVER_URL", "https://menhir.invalid/api/noticing/deliver")
    monkeypatch.setenv("MENHIR_AGENT_KEY", "agent-key-123")
    monkeypatch.delenv("MENHIR_BACKEND_URL", raising=False)
    monkeypatch.delenv("MENHIR_TURN_EVIDENCE_ENABLED", raising=False)
    return local_db


_HOOK_PROMPT = "please fix C:/secret/x.py and email bob@example.com about the CI pytest slowdown"


def _run_hook(prompt: str = _HOOK_PROMPT) -> str | None:
    return hook_common.collect_hook_noticing_context(
        {
            "session_id": "conv-1",
            "prompt": prompt,
            "repository": "menhir",
            "project": "menhir",
        },
        git_fn=lambda args, cwd: None,
        noticing_enabled=True,
    )


@pytest.mark.parametrize(
    "failure",
    ["401", "403", "404", "500", "invalid_json", "connection_refused"],
)
def test_hook_fails_closed_without_touching_local_sqlite(
    failure: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local_db = _hook_env(monkeypatch, tmp_path)
    sqlite_opens: list[Any] = []

    def _spy_connect(*args: Any, **kwargs: Any) -> Any:
        sqlite_opens.append(args)
        raise sqlite3.OperationalError("local sqlite must not be opened by the hook")

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    requests: list[urllib.request.Request] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        requests.append(req)
        if failure.isdigit():
            raise urllib.error.HTTPError(req.full_url, int(failure), "err", {}, None)  # type: ignore[arg-type]
        if failure == "invalid_json":
            return _FakeResponse(b"<html>not json</html>")
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    assert _run_hook() is None
    assert len(requests) == 1, "the hook must ask the server exactly once and never retry locally"
    assert sqlite_opens == []
    assert not local_db.exists()
    assert not local_db.parent.exists()
    assert not list(tmp_path.rglob("*.db"))
    assert requests[0].get_header("Authorization") == "Bearer agent-key-123"


def test_hook_posts_identifier_tokens_never_the_raw_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _hook_env(monkeypatch, tmp_path)
    bodies: list[dict[str, Any]] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        bodies.append(json.loads(req.data.decode("utf-8")))  # type: ignore[union-attr]
        return _FakeResponse(json.dumps({"alerts": []}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    long_prompt = _HOOK_PROMPT + " " + " ".join(f"word{i}x" for i in range(120)) + " " + "z" * 200
    for prompt in (_HOOK_PROMPT, long_prompt):
        assert _run_hook(prompt) is None  # no alerts -> nothing printed
    assert len(bodies) == 2
    for body in bodies:
        query = body["query"]
        assert "C:/secret/x.py" not in query
        assert "secret/x" not in query
        assert "bob@example.com" not in query
        assert "@" not in query and "/" not in query and ":" not in query and "." not in query
        tokens = query.split(" ")
        assert tokens and len(tokens) <= 40
        assert all(_TOKEN_RE.fullmatch(t) for t in tokens), tokens
        assert "secret" in tokens  # identifier tokens survive; the path as a whole does not
    # a 200 character blob is not an identifier token (max 64) and must be dropped
    assert not any(len(t) > 64 for t in bodies[1]["query"].split(" "))


def test_hook_sanitizes_server_alert_text_and_reports_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _hook_env(monkeypatch, tmp_path)
    alerts = [
        {"text": f"NOTICING ALERT {i}\n\x1b[31mcaf\u00e9\r\n" + "x" * 500} for i in range(5)
    ]
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResponse(json.dumps({"alerts": alerts}).encode()),
    )
    out = _run_hook()
    assert out is not None
    lines = out.split("\n")
    assert len(lines) == 4  # at most 3 alerts + the session line
    for line in lines[:3]:
        assert len(line) <= 300
        assert all(" " <= ch <= "~" for ch in line)
        assert line.startswith("NOTICING ALERT")
    assert lines[3] == (
        "Noticing session: conv-1 (pass session_id to build_context to avoid repeats)"
    )


# ---------------------------------------------------------------------------
# 5. Route auth (C6)
# ---------------------------------------------------------------------------


def _fake_request(*, enabled: bool = True, body: dict[str, Any] | None = None) -> Any:
    async def _json() -> dict[str, Any]:
        return body or {}

    runtime_ctx = SimpleNamespace(
        built=SimpleNamespace(settings=SimpleNamespace(noticing_enabled=enabled))
    )
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(runtime_ctx=runtime_ctx)),
        headers={},
        state=SimpleNamespace(),
        json=_json,
    )


def _pin(monkeypatch: pytest.MonkeyPatch, pinned: str) -> None:
    monkeypatch.setattr("menhir.mcp.contracts.get_pinned_namespace", lambda: pinned)
    monkeypatch.setattr("menhir.api.routes_support.get_pinned_namespace", lambda: pinned)


def _call_as_tier(tier: str, coro_factory: Any) -> Any:
    token = bind_request_tier(tier)
    try:
        return asyncio.run(coro_factory())
    finally:
        reset_request_tier(token)


def test_deliver_route_refuses_readonly_tier_and_writes_no_claims(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "route.db"
    _persist_alarms(
        db, [{"ns": "tenant_1", "subject": "tool/recall_memories"}], anchor=datetime.now(UTC)
    )
    monkeypatch.setattr("menhir.services.noticing_delivery.default_telemetry_db_path", lambda: db)
    _pin(monkeypatch, "")
    before = _all_noticing_rows(db)
    body = {"session_id": "s-ro", "operation": "recall_memories", "namespace": "tenant_1"}

    with pytest.raises(HTTPException) as exc:
        _call_as_tier("readonly", lambda: noticing_deliver(_fake_request(body=body)))
    assert exc.value.status_code == 403
    assert _all_noticing_rows(db) == before

    # Control: an agent-tier caller is allowed, and its claim is written.
    ok = _call_as_tier("agent", lambda: noticing_deliver(_fake_request(body=body)))
    assert ok["enabled"] is True
    assert [a["namespace"] for a in ok["alerts"]] == ["tenant_1"]
    assert _table_rows(db, "noticing_deliveries")


def test_status_route_pinned_client_gets_only_its_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "route_status.db"
    _persist_alarms(
        db,
        [
            {"ns": "tenant_a", "subject": "tool/recall_memories"},
            {"ns": "tenant_b", "subject": "tool/recall_memories"},
            {"ns": "_deployment", "subject": "tool/recall_memories"},
        ],
        anchor=datetime.now(UTC),
    )
    monkeypatch.setattr("menhir.services.noticing_status.default_telemetry_db_path", lambda: db)
    _pin(monkeypatch, "tenant_a")
    request = _fake_request()
    request.headers = {"x-menhir-namespace": "tenant_b"}

    for asked in ("tenant_b", "_deployment", ""):
        res = _call_as_tier(
            "readonly", lambda asked=asked: noticing_status(request, subject_prefix="", namespace=asked)
        )
        assert res["scope"] == "tenant_a"
        assert {b["namespace"] for b in res["baselines"]} == {"tenant_a"}
        assert {a["namespace"] for a in res["open_alarms"]} == {"tenant_a"}

    # The deliver route applies the same pin even when the body asks for another namespace.
    body = {"session_id": "s-pin", "operation": "recall_memories", "namespace": "tenant_b"}
    monkeypatch.setattr("menhir.services.noticing_delivery.default_telemetry_db_path", lambda: db)
    delivered = _call_as_tier("agent", lambda: noticing_deliver(_fake_request(body=body)))
    assert [a["namespace"] for a in delivered["alerts"]] == ["tenant_a"]


# ---------------------------------------------------------------------------
# 6. Lease loss / stale snapshot (persist_noticing_rebuild)
# ---------------------------------------------------------------------------


def _baseline(ns: str, subject: str, built: datetime) -> BaselineRecord:
    return BaselineRecord(
        namespace=ns,
        subject=subject,
        signal="duration_ms",
        kind="number",
        normal={"median": 10.0, "spread": 1.0},
        n_eff=20.0,
        first_seen_at=(built - timedelta(days=1)).isoformat(),
        last_seen_at=built.isoformat(),
        built_at=built.isoformat(),
        source_cutoff={},
    )


def _seed_for_persist(db: Path, built: datetime) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn,
            baselines=[_baseline("tenant_1", "tool/old_op", built)],
            states=[
                StateRecord(
                    key="tenant_1|tool/old_op|duration_ms|shift|shift_up",
                    state="ALERTED",
                    alert_key="shift_up",
                    onset_at=built.isoformat(),
                    last_notice_id="aaaa1111bbbb2222",
                    last_notice_at=built.isoformat(),
                    magnitude=2.0,
                )
            ],
            notices=[
                Notice(
                    notice_id="aaaa1111bbbb2222",
                    kind="shift_up",
                    subject="tool/old_op",
                    signal="duration_ms",
                    namespace="tenant_1",
                    detector="shift",
                    onset_at=built,
                    noticed_at=built,
                    observed={"median": 50.0},
                    expected={"median": 10.0},
                    evidence=[("mcp_events", "1")],
                )
            ],
        )


def _new_generation(built: datetime) -> dict[str, Any]:
    return {
        "baselines": [_baseline("tenant_2", "tool/new_op", built)],
        "states": [],
        "notices": [
            Notice(
                notice_id="cccc3333dddd4444",
                kind="shift_up",
                subject="tool/new_op",
                signal="duration_ms",
                namespace="tenant_2",
                detector="shift",
                onset_at=built,
                noticed_at=built,
                observed={"median": 70.0},
                expected={"median": 10.0},
                evidence=[("mcp_events", "2")],
            )
        ],
    }


def test_lease_lost_before_commit_rolls_back_every_table(tmp_path: Path) -> None:
    db = tmp_path / "lease.db"
    built = NOW - timedelta(hours=3)
    _seed_for_persist(db, built)
    before = _all_noticing_rows(db)
    assert before["noticing_baselines"] and before["noticing_notices"]

    def _lost() -> None:
        raise RuntimeError("lease lost")

    with contextlib.closing(sqlite3.connect(db)) as conn:
        with pytest.raises(RuntimeError, match="lease lost"):
            persist_noticing_rebuild(
                conn, require_lease=_lost, snapshot_built_at=NOW, **_new_generation(NOW)
            )
        assert not conn.in_transaction
    assert _all_noticing_rows(db) == before

    # Control: with a healthy lease the same generation does replace the tables.
    with contextlib.closing(sqlite3.connect(db)) as conn:
        persist_noticing_rebuild(
            conn, require_lease=lambda: None, snapshot_built_at=NOW, **_new_generation(NOW)
        )
    assert _all_noticing_rows(db) != before


def test_stale_snapshot_older_than_stored_baselines_changes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "stale.db"
    newest = NOW
    _seed_for_persist(db, newest)
    before = _all_noticing_rows(db)

    with contextlib.closing(sqlite3.connect(db)) as conn:
        res = persist_noticing_rebuild(
            conn,
            snapshot_built_at=newest - timedelta(hours=2),
            **_new_generation(newest - timedelta(hours=2)),
        )
        assert not conn.in_transaction
    assert res["stale_snapshot"] == 1
    assert res["notices_inserted"] == 0 and res["baselines_written"] == 0
    assert _all_noticing_rows(db) == before

    # Control: an equal-or-newer snapshot is accepted.
    with contextlib.closing(sqlite3.connect(db)) as conn:
        res2 = persist_noticing_rebuild(
            conn,
            snapshot_built_at=newest + timedelta(hours=1),
            **_new_generation(newest + timedelta(hours=1)),
        )
    assert not res2.get("stale_snapshot")
    assert _all_noticing_rows(db) != before


# ---------------------------------------------------------------------------
# 7. Malformed sources
# ---------------------------------------------------------------------------


def test_malformed_ci_and_test_logs_do_not_break_rebuild(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        for k in range(5):
            _insert_mcp(conn, "tenant_1", NOW - timedelta(days=1) + timedelta(hours=k))
        conn.commit()

    ts = (NOW - timedelta(days=1)).isoformat()

    def ci(**over: Any) -> str:
        rec = {
            "repo": "ctharvey/menhir",
            "workflow": "CI",
            "job": "pytest",
            "run_id": 1,
            "job_id": 2,
            "completed_at": ts,
            "conclusion": "success",
            "duration_ms": 1000,
        }
        rec.update(over)
        return json.dumps(rec)

    lines = [
        ci(run_id=10).encode(),  # valid
        ci(run_id=11, duration_ms="12s").encode(),
        ci(run_id=12, duration_ms=None).encode(),
        ci(run_id="run 1").encode(),
        ci(run_id=13).replace("1000", "NaN").encode(),
        ci(run_id=14).replace("1000", "Infinity").encode(),
        ci(run_id=15).replace("1000", "-Infinity").encode(),
        b"\xff\xfe\x00 definitely not utf-8 {\n".rstrip(b"\n"),
        b"[1, 2, 3]",
        b"{truncated",
    ]
    ci_log = tmp_path / "ci.jsonl"
    ci_log.write_bytes(b"\n".join(lines) + b"\n")

    test_ts = (NOW - timedelta(days=1)).isoformat()
    test_rows = [
        {"run_id": "t1", "repo": "menhir", "suite": "unit", "at": test_ts, "exit_code": 0, "duration_ms": 5000},
        {"run_id": "t2", "repo": "menhir", "suite": "unit", "at": test_ts, "exit_code": None, "duration_ms": "12s"},
        {"run_id": "t3", "repo": "menhir", "suite": "unit", "at": test_ts, "exit_code": "x", "collected": "many"},
        {"run_id": "run 4", "repo": "menhir", "suite": "unit", "at": test_ts, "exit_code": 1, "duration_ms": 1e999},
    ]
    test_log = tmp_path / "tests.jsonl"
    test_log.write_bytes(
        b"\n".join(json.dumps(r).encode() for r in test_rows) + b"\n\xff\xfe broken\n"
    )

    res = rebuild_noticing_sync(db, ci_log=ci_log, test_log=test_log, now=NOW)
    assert res["baselines_written"] > 0
    with contextlib.closing(sqlite3.connect(db)) as conn:
        subjects = {r[0] for r in conn.execute("SELECT DISTINCT subject FROM noticing_baselines")}
    assert "tool/recall_memories" in subjects  # sqlite source still folded
    assert any(s.startswith("ci/") and s.endswith("/pytest") for s in subjects)
    assert any(s.startswith("test/") for s in subjects)

    # A log path that is a directory: the rebuild survives and the other sources are folded.
    a_dir = tmp_path / "logs_dir"
    a_dir.mkdir()
    db2 = _new_db(tmp_path, "second.db")
    with contextlib.closing(sqlite3.connect(db2)) as conn:
        for k in range(5):
            _insert_mcp(conn, "tenant_1", NOW - timedelta(days=1) + timedelta(hours=k))
        conn.commit()
    res2 = rebuild_noticing_sync(db2, ci_log=a_dir, test_log=a_dir, now=NOW)
    assert res2["baselines_written"] > 0
    stats = AdapterStats()
    assert list(iter_ci_runs(a_dir, stats=stats)) == []


# ---------------------------------------------------------------------------
# 8. Evidence identifiers
# ---------------------------------------------------------------------------


def test_identifier_shaped_run_ids_never_persist_email_fragments(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    ci = tmp_path / "ci.jsonl"
    _write_ci(ci, _ci_history_rows(resolved=False, slow_run_id="alice@example.com"))
    t0 = _PYTEST_ONSET + timedelta(hours=1)
    res = rebuild_noticing_sync(db, ci_log=ci, test_log=None, now=t0)
    assert res["notices_inserted"] >= 1

    with contextlib.closing(sqlite3.connect(db)) as conn:
        ev = [json.loads(r[0]) for r in conn.execute("SELECT evidence_json FROM noticing_notices")]
    assert any(ref[0] == "ci_runs" for evidence in ev for ref in evidence), "no CI evidence recorded"

    dump = "\n".join(
        "\n".join(rows) for table, rows in _all_noticing_rows(db).items()
    )
    status = json.dumps(get_noticing_status_sync(db, noticing_enabled=True, now=t0), default=str)
    alerts = deliver_contextual_alerts_sync(
        _ctx("sess-evid", namespace="menhir", query="check CI pytest duration"),
        db_path=db,
        noticing_enabled=True,
        now=t0,
    )
    assert alerts, "the fixture must produce a deliverable alert to be a meaningful check"
    everything = dump + status + json.dumps(alerts, default=str)
    for needle in ("alice", "bob", "@", "example.com"):
        assert needle not in everything, f"{needle!r} leaked into noticing storage/output"


# ---------------------------------------------------------------------------
# 9. Fold version (C2)
# ---------------------------------------------------------------------------


def test_foreign_fold_versions_invisible_and_untouched_by_rebuild(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    for version in (1, 3):
        _persist_alarms(
            db,
            [{"ns": f"fold{version}", "subject": "tool/recall_memories", "magnitude": 9.0}],
            fold_version=version,
        )
    _persist_alarms(db, [{"ns": "fold2", "subject": "tool/recall_memories"}])  # control

    def foreign(table: str) -> list[str]:
        return _table_rows(db, table, "WHERE fold_version IN (1, 3)")

    foreign_before = {t: foreign(t) for t in ("noticing_baselines", "noticing_state", "noticing_notices")}
    assert all(foreign_before.values())

    status = get_noticing_status_sync(db, noticing_enabled=True, now=NOW)
    assert {b["namespace"] for b in status["baselines"]} == {"fold2"}
    assert {a["namespace"] for a in status["open_alarms"]} == {"fold2"}

    alerts = deliver_contextual_alerts_sync(
        _ctx("sess-fold", operation="recall_memories"), db_path=db, noticing_enabled=True, now=NOW
    )
    assert [a["namespace"] for a in alerts] == ["fold2"]

    calls: list[dict[str, Any]] = []

    def ingest(**kw: Any) -> dict[str, str]:
        calls.append(kw)
        return {"status": "queued", "episode_id": f"00000000-0000-4000-8000-{len(calls):012d}"}

    with contextlib.closing(sqlite3.connect(db)) as conn:
        promote_open_notices(
            conn, ingest_fn=ingest, allowed_sources=("mcp",), allowed_detectors=("shift",)
        )
    assert [c["namespace"] for c in calls] == ["fold2"]
    with contextlib.closing(sqlite3.connect(db)) as conn:
        states = dict(conn.execute("SELECT namespace, state FROM noticing_notices").fetchall())
    assert states["fold1"] == "OPEN" and states["fold3"] == "OPEN"
    assert states["fold2"] == "PROMOTED"

    rebuild_noticing_sync(db, ci_log=None, test_log=None, now=NOW + timedelta(hours=1))
    assert {t: foreign(t) for t in foreign_before} == foreign_before
    # The rebuild only replaced its own generation (fold 2 had no source rows to rebuild from).
    assert _table_rows(db, "noticing_baselines", "WHERE fold_version = 2") == []


# ---------------------------------------------------------------------------
# 11. Session identity (C5)
# ---------------------------------------------------------------------------


def test_env_session_id_is_never_a_conversation_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_SESSION_ID", "process-wide-shared")

    def _no_session() -> Any:
        raise RuntimeError("menhir runtime is not ready")

    monkeypatch.setattr("menhir.mcp.service_access.get_mcp_session", _no_session)
    assert resolve_delivery_session_id(None) == ""
    assert resolve_delivery_session_id("") == ""

    monkeypatch.setattr(
        "menhir.mcp.service_access.get_mcp_session", lambda: SimpleNamespace(session_id="mcp-sess")
    )
    assert resolve_delivery_session_id(None) == "mcp-sess"
    assert resolve_delivery_session_id("explicit-sess") == "explicit-sess"


def test_sessions_do_not_suppress_each_other_and_claims_are_hashed(tmp_path: Path) -> None:
    db = tmp_path / "sessions.db"
    _persist_alarms(db, [{"ns": "tenant_1", "subject": "tool/recall_memories"}])

    def ask(session: str) -> list[dict[str, Any]]:
        return deliver_contextual_alerts_sync(
            _ctx(session, operation="recall_memories", namespace="tenant_1"),
            db_path=db,
            noticing_enabled=True,
            now=NOW,
        )

    assert len(ask("conv-A")) == 1
    assert ask("conv-A") == []  # same conversation: deduplicated
    assert len(ask("conv-B")) == 1  # other conversation: not suppressed

    long_a = "a" * 200
    long_b = "a" * 64 + "b" * 136  # identical for the first 64 chars, differs only afterwards
    assert len(ask(long_a)) == 1
    assert len(ask(long_b)) == 1
    assert ask(long_a) == [] and ask(long_b) == []

    with contextlib.closing(sqlite3.connect(db)) as conn:
        claim_ids = {r[0] for r in conn.execute("SELECT session_id FROM noticing_deliveries")}
    expected = {hashlib.sha256(s.encode()).hexdigest()[:32] for s in ("conv-A", "conv-B", long_a, long_b)}
    assert claim_ids == expected
    assert not any("conv-" in c or c.startswith("aaaa") for c in claim_ids)


def test_no_session_returns_capped_alerts_without_writing_claims(tmp_path: Path) -> None:
    db = tmp_path / "nosession.db"
    ops = ["recall_memories", "add_memory", "list_todos", "get_context", "view_entropy"]
    _persist_alarms(
        db,
        [
            {"ns": "tenant_1", "subject": f"tool/{op}", "magnitude": 2.0 + i}
            for i, op in enumerate(ops)
        ],
    )
    before = _table_rows(db, "noticing_deliveries")
    ctx = _ctx("", query=" ".join(ops), namespace="tenant_1")
    first = deliver_contextual_alerts_sync(ctx, db_path=db, noticing_enabled=True, now=NOW)
    second = deliver_contextual_alerts_sync(ctx, db_path=db, noticing_enabled=True, now=NOW)
    assert len(first) == 3 and len(second) == 3  # capped, never deduplicated
    assert [a["subject"] for a in first] == [
        "tool/view_entropy",
        "tool/get_context",
        "tool/list_todos",
    ]  # highest magnitude first
    assert _table_rows(db, "noticing_deliveries") == before == []


# ---------------------------------------------------------------------------
# 12. Staleness (I10)
# ---------------------------------------------------------------------------


def test_stale_alarm_is_not_delivered_but_fresh_one_is(tmp_path: Path) -> None:
    db = tmp_path / "stale_alarm.db"
    _persist_alarms(
        db,
        [
            {"ns": "tenant_1", "subject": "tool/old_op", "age_h": 25.0},
            {"ns": "tenant_1", "subject": "tool/new_op", "age_h": 23.0},
        ],
    )
    alerts = deliver_contextual_alerts_sync(
        _ctx("sess-stale", query="old_op new_op", namespace="tenant_1"),
        db_path=db,
        noticing_enabled=True,
        now=NOW,
    )
    assert [a["subject"] for a in alerts] == ["tool/new_op"]


# ---------------------------------------------------------------------------
# 13. Flag off
# ---------------------------------------------------------------------------


def test_flag_off_registers_nothing_delivers_nothing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sched = MaintenanceScheduler(
        ingest_service=MagicMock(),
        graph_adapter=MagicMock(),
        noticing_enabled=False,
        noticing_promotion_enabled=True,
        noticing_promotion_sources=("ci",),
        noticing_promotion_detectors=("shift",),
    )
    assert "rebuild_noticing" not in sched._jobs

    db = tmp_path / "off.db"
    _persist_alarms(db, [{"ns": "tenant_1", "subject": "tool/recall_memories"}])
    before = _all_noticing_rows(db)
    assert before["noticing_state"]

    off = get_noticing_status_sync(db, noticing_enabled=False, now=NOW)
    assert off["enabled"] is False
    assert off["baselines"] == [] and off["open_alarms"] == []

    ctx = _ctx("sess-off", operation="recall_memories", namespace="tenant_1")
    assert deliver_contextual_alerts_sync(ctx, db_path=db, noticing_enabled=False, now=NOW) == []
    monkeypatch.delenv("MENHIR_NOTICING_ENABLED", raising=False)
    assert deliver_contextual_alerts_sync(ctx, db_path=db, now=NOW) == []
    monkeypatch.setenv("MENHIR_NOTICING_ENABLED", "false")
    assert deliver_contextual_alerts_sync(ctx, db_path=db, now=NOW) == []

    # Route-level: the server flag is off, so the endpoint answers empty and claims nothing.
    monkeypatch.setattr("menhir.services.noticing_delivery.default_telemetry_db_path", lambda: db)
    _pin(monkeypatch, "")
    res = _call_as_tier(
        "agent",
        lambda: noticing_deliver(
            _fake_request(enabled=False, body={"session_id": "s", "operation": "recall_memories"})
        ),
    )
    assert res == {"enabled": False, "alerts": []}
    assert _all_noticing_rows(db) == before


def test_io_helpers_stay_ascii() -> None:
    # Guard against an accidental non-ASCII literal slipping into this module.
    source = Path(__file__).read_text(encoding="utf-8")
    assert source.isascii()
    assert not source.startswith("\ufeff")
    assert io.StringIO(source).read() == source
