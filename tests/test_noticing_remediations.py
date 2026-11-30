"""Regression tests for the 5 prior noticing remediations across P0, P1, P2, and P3."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from menhir.domain.noticing import Observation, ValueKind
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.noticing_store import (
    DigestRecord,
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.noticing_detectors import NoticingEngine
from menhir.services.noticing_promotion import promote_open_notices
from menhir.services.noticing_service import rebuild_noticing_sync
from menhir.services.noticing_status import get_noticing_status_sync


def test_stopped_notice_is_namespace_scoped_in_both_window_and_evidence() -> None:
    """Activity in tenant_b must NOT trigger a stopped alert in tenant_a; only tenant_a's
    own active window may trigger it, citing only deciding-window refs from tenant_a."""
    engine = NoticingEngine()
    base = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    # 80 active hours of tool/recall in tenant_a (5 calls/hour).
    for h in range(80):
        for c in range(5):
            t = base + timedelta(hours=h, minutes=c * 5)
            engine.step(
                Observation(
                    subject="tool/recall",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=t,
                    namespace="tenant_a",
                    evidence_ref=("mcp_events", f"a_old_{h}_{c}"),
                )
            )
    # Next 4 hours: ONLY tenant_b is active -> tenant_a is idle, so NO stopped alert for tenant_a!
    notices_b_only = []
    for h in range(80, 84):
        t = base + timedelta(hours=h)
        notices_b_only.extend(
            engine.step(
                Observation(
                    subject="tool/recall",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=t,
                    namespace="tenant_b",
                    evidence_ref=("mcp_events", f"b_{h}"),
                )
            )
        )
    notices_b_only.extend(engine.finish(base + timedelta(hours=84)))
    assert [n for n in notices_b_only if n.detector == "stopped" and n.namespace == "tenant_a"] == []

    # Now another tool in tenant_a IS active for 4 hours while tool/recall stays silent ->
    # tenant_a SHOULD fire stopped, citing ONLY deciding-window refs (a_win_*) from tenant_a!
    notices_a_active = []
    for h in range(84, 88):
        t = base + timedelta(hours=h)
        notices_a_active.extend(
            engine.step(
                Observation(
                    subject="tool/add_memory",
                    signal="calls",
                    kind=ValueKind.OCCURRENCE,
                    value=None,
                    at=t,
                    namespace="tenant_a",
                    evidence_ref=("mcp_events", f"a_win_{h}"),
                )
            )
        )
    notices_a_active.extend(engine.finish(base + timedelta(hours=88)))
    stopped = [n for n in notices_a_active if n.detector == "stopped" and n.namespace == "tenant_a"]
    assert len(stopped) == 1
    assert stopped[0].evidence
    assert all(ref[1].startswith("a_win_") for ref in stopped[0].evidence)


def test_promotion_rejects_failed_replay_and_preserves_recovery_on_retry(tmp_path: Path) -> None:
    """Failed ingest replays stay PROMOTING, and cleared follow-ups stay OPEN until parent promotes."""
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)
    onset = "2026-11-20T12:00:00+00:00"
    with contextlib.closing(connect_telemetry_db(db_path)) as conn:
        initialize_noticing_schema(conn)
        conn.execute(
            """
            INSERT INTO noticing_notices (
                notice_id, namespace, subject, signal, detector, kind,
                onset_at, noticed_at, observed_json, expected_json,
                evidence_json, after_event, state, promoted_episode_uuid, promoted_at, fold_version
            ) VALUES
                ('n_alarm', 'menhir', 'tool/recall', 'duration_ms', 'shift', 'shift_up',
                 ?, '2026-11-20T12:05:00+00:00', '{"median": 400}', '{"median": 100}',
                 '[["mcp_events","1"]]', NULL, 'OPEN', NULL, NULL, 2),
                ('n_clear', 'menhir', 'tool/recall', 'duration_ms', 'shift', 'cleared',
                 ?, '2026-11-20T13:00:00+00:00', '{"median": 105}', '{"median": 100}',
                 '[["mcp_events","2"]]', NULL, 'OPEN', NULL, NULL, 2)
            """,
            (onset, onset),
        )
        conn.commit()

        # Pass 1: transient ingest exception -> alarm stays PROMOTING (retried), follow-up stays OPEN.
        def _boom(**kw: object) -> dict[str, str]:
            raise ConnectionError("transient")

        res1 = promote_open_notices(
            conn,
            ingest_fn=_boom,
            allowed_sources={"mcp"},
            allowed_detectors={"shift"},
        )
        assert res1["promoted"] == 0

        states1 = {
            r[0]: r[1]
            for r in conn.execute("SELECT notice_id, state FROM noticing_notices").fetchall()
        }
        assert states1["n_alarm"] == "PROMOTING"
        assert states1["n_clear"] == "OPEN"

        # Pass 2: ingest succeeds -> BOTH n_alarm and n_clear promote cleanly.
        calls: list[str] = []

        def _ok_ingest(**kw: object) -> dict[str, str]:
            calls.append(str(kw["idempotency_key"]))
            return {"status": "queued", "episode_id": f"00000000-0000-4000-8000-{len(calls):012d}"}

        res2 = promote_open_notices(
            conn,
            ingest_fn=_ok_ingest,
            allowed_sources={"mcp"},
            allowed_detectors={"shift"},
        )
        assert res2["promoted"] == 2
        assert res2["failed"] == 0
        assert res2["skipped"] == 0

        # Failed replay (real Menhir shape: status=queued, processing_state=FAILED) is terminal
        # FAILED replay_failed, is never marked PROMOTED, and its follow-up cannot promote.
        conn.execute(
            """
            INSERT INTO noticing_notices (
                notice_id, namespace, subject, signal, detector, kind,
                onset_at, noticed_at, observed_json, expected_json,
                evidence_json, after_event, state, promoted_episode_uuid, promoted_at, fold_version
            ) VALUES
                ('n_alarm2', 'menhir', 'tool/other', 'duration_ms', 'shift', 'shift_up',
                 ?, '2026-11-20T14:05:00+00:00', '{"median": 400}', '{"median": 100}',
                 '[["mcp_events","3"]]', NULL, 'OPEN', NULL, NULL, 2),
                ('n_clear2', 'menhir', 'tool/other', 'duration_ms', 'shift', 'cleared',
                 ?, '2026-11-20T15:00:00+00:00', '{"median": 105}', '{"median": 100}',
                 '[["mcp_events","4"]]', NULL, 'OPEN', NULL, NULL, 2)
            """,
            (onset, onset),
        )
        conn.commit()
        res3 = promote_open_notices(
            conn,
            ingest_fn=lambda **kw: {
                "status": "queued",
                "processing_state": "FAILED",
                "episode_id": "ep_bad",
            },
            allowed_sources={"mcp"},
            allowed_detectors={"shift"},
        )
        assert res3["promoted"] == 0
        rows3 = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT notice_id, state, promotion_error_code FROM noticing_notices"
                " WHERE notice_id IN ('n_alarm2', 'n_clear2')"
            ).fetchall()
        }
        assert rows3["n_alarm2"] == ("FAILED", "replay_failed")
        assert rows3["n_clear2"][0] == "FAILED"


def test_closed_digest_does_not_shrink_after_source_retention(tmp_path: Path) -> None:
    """A week partly outside source retention is frozen; a complete-window week is recomputed."""
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)
    wk_frozen = "2026-11-02T00:00:00+00:00"
    wk_full = "2026-11-09T00:00:00+00:00"

    def _digest(week: str, median: float, n_eff: float, built_at: str, complete: bool) -> DigestRecord:
        return DigestRecord(
            namespace="menhir",
            subject="tool/recall",
            signal="duration_ms",
            week_start=week,
            kind="number",
            normal={"median": median, "mad": 5.0},
            n_eff=n_eff,
            notice_counts={},
            built_at=built_at,
            fold_version=2,
            complete_window=complete,
        )

    with contextlib.closing(connect_telemetry_db(db_path)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn,
            baselines=[],
            states=[],
            notices=[],
            digests=[
                _digest(wk_frozen, 50.0, 200.0, "2026-11-10T00:00:00+00:00", True),
                _digest(wk_full, 60.0, 200.0, "2026-11-10T00:00:00+00:00", True),
            ],
            fold_version=2,
        )

        # Source retention pruned part of wk_frozen (complete_window=False) -> never overwritten.
        # wk_full is still fully inside retention -> recomputed and overwritten.
        persist_noticing_rebuild(
            conn,
            baselines=[],
            states=[],
            notices=[],
            digests=[
                _digest(wk_frozen, 90.0, 40.0, "2026-11-25T00:00:00+00:00", False),
                _digest(wk_full, 65.0, 150.0, "2026-11-25T00:00:00+00:00", True),
            ],
            fold_version=2,
        )

        rows = {
            r[0]: (float(r[1]), json.loads(r[2])["median"])
            for r in conn.execute(
                "SELECT week_start, n_eff, normal_json FROM noticing_digests"
            ).fetchall()
        }
        assert rows[wk_frozen] == (200.0, 50.0)
        assert rows[wk_full] == (150.0, 65.0)


def test_noticing_status_includes_recent_ci_and_local_test_readings(tmp_path: Path) -> None:
    """get_noticing_status_sync must populate `recent` 1h readings for CI and local-test logs."""
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    ci_log = tmp_path / "ci.jsonl"
    test_log = tmp_path / "tests.jsonl"

    ci_rows = [
        {
            "run_id": 100 + i,
            "job_id": 200 + i,
            "repo": "ctharvey/menhir",
            "workflow": "CI",
            "job": "pytest",
            "conclusion": "success",
            "started_at": (now - timedelta(minutes=30 - i * 5)).isoformat(),
            "completed_at": (now - timedelta(minutes=29 - i * 5)).isoformat(),
            "duration_ms": 62_000.0,
        }
        for i in range(3)
    ]
    test_rows = [
        {
            "run_id": f"tr_{i}",
            "repo": "menhir",
            "suite": "unit",
            "outcome": "passed",
            "at": (now - timedelta(minutes=20 - i * 5)).isoformat(),
            "duration_ms": 14_000.0,
        }
        for i in range(3)
    ]
    ci_log.write_text("\n".join(json.dumps(r) for r in ci_rows) + "\n", encoding="utf-8")
    test_log.write_text("\n".join(json.dumps(r) for r in test_rows) + "\n", encoding="utf-8")

    rebuild_noticing_sync(db_path=db_path, ci_log=ci_log, test_log=test_log, now=now)

    status = get_noticing_status_sync(
        db_path=db_path,
        noticing_enabled=True,
        now=now,
        ci_log=ci_log,
        test_log=test_log,
    )
    by_subj_sig = {(b["subject"], b["signal"]): b for b in status["baselines"]}
    ci_base = by_subj_sig[("ci/ctharvey_menhir/ci/pytest", "duration_ms")]
    test_base = by_subj_sig[("test/menhir/unit", "duration_ms")]
    assert ci_base["recent"] is not None
    assert ci_base["recent"]["n_1h"] == 3
    assert test_base["recent"] is not None
    assert test_base["recent"]["n_1h"] == 3


def test_configured_ci_and_test_logs_feed_both_settings_and_rebuild(
    tmp_path: Path, monkeypatch
) -> None:
    """MENHIR_NOTICING_CI_LOG and MENHIR_NOTICING_TEST_LOG must wire into MemorySettings
    and into rebuild_noticing_sync when called without explicit log args (scheduler path)."""
    from menhir.config import MemorySettings

    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    ci_log = tmp_path / "ci_env.jsonl"
    test_log = tmp_path / "test_env.jsonl"
    ci_log.write_text(
        json.dumps(
            {
                "run_id": 1,
                "job_id": 2,
                "repo": "ctharvey/menhir",
                "workflow": "CI",
                "job": "lint",
                "conclusion": "success",
                "started_at": (now - timedelta(minutes=10)).isoformat(),
                "completed_at": (now - timedelta(minutes=9)).isoformat(),
                "duration_ms": 22_000.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    test_log.write_text(
        json.dumps(
            {
                "run_id": "t1",
                "repo": "menhir",
                "suite": "smoke",
                "outcome": "passed",
                "at": (now - timedelta(minutes=5)).isoformat(),
                "duration_ms": 9_000.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MENHIR_NOTICING_CI_LOG", str(ci_log))
    monkeypatch.setenv("MENHIR_NOTICING_TEST_LOG", str(test_log))

    settings = MemorySettings.from_env()
    assert settings.noticing_ci_log == ci_log
    assert settings.noticing_test_log == test_log

    # Call rebuild_noticing_sync WITHOUT explicit ci_log/test_log (default scheduler path).
    rebuild_noticing_sync(db_path=db_path, now=now)

    status = get_noticing_status_sync(db_path=db_path, noticing_enabled=True, now=now)
    subjects = {b["subject"] for b in status["baselines"]}
    assert "ci/ctharvey_menhir/ci/lint" in subjects
    assert "test/menhir/smoke" in subjects


def test_noise_tuning_suppresses_cancelled_default_tier_and_e2e_namespaces() -> None:
    """Tuning: `conclusion=cancelled` and `service_tier=default` do not fire `novel`,
    non-default service tiers still do, and `e2e*` namespaces are treated as ephemeral."""
    from menhir.services.noticing_adapters import _is_ephemeral_namespace

    assert _is_ephemeral_namespace("e2e12_#")
    assert _is_ephemeral_namespace("e2e13s_#")
    assert _is_ephemeral_namespace("e2e_smoke")
    assert not _is_ephemeral_namespace("menhir")

    engine = NoticingEngine()
    t0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    n1 = engine.step(
        Observation(
            subject="ci/archolith_menhir/release/job1",
            signal="conclusion",
            kind=ValueKind.CATEGORY,
            value="cancelled",
            at=t0,
            namespace="_deployment",
            evidence_ref=("ci_runs", "1:1"),
        )
    )
    assert [n for n in n1 if n.detector == "novel"] == []

    n2 = engine.step(
        Observation(
            subject="llm/chat/completions/gpt/ep/run=live",
            signal="service_tier",
            kind=ValueKind.CATEGORY,
            value="default",
            at=t0 + timedelta(minutes=1),
            namespace="_deployment",
            evidence_ref=("llm_usage_events", "u1"),
        )
    )
    assert [n for n in n2 if n.detector == "novel"] == []

    n3 = engine.step(
        Observation(
            subject="llm/chat/completions/gpt/ep/run=live",
            signal="service_tier",
            kind=ValueKind.CATEGORY,
            value="flex",
            at=t0 + timedelta(minutes=2),
            namespace="_deployment",
            evidence_ref=("llm_usage_events", "u2"),
        )
    )
    assert len([n for n in n3 if n.detector == "novel"]) == 1
