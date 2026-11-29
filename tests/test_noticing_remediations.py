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


def test_stopped_notice_never_attaches_cross_namespace_evidence() -> None:
    """A `stopped` notice in tenant_a must never attach activity refs from tenant_b."""
    engine = NoticingEngine()
    base = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    # 80 active hours of tool/recall in tenant_a (5 calls/hour so baseline rate >= 5/h).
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
                    evidence_ref=("mcp_events", f"a_{h}_{c}"),
                )
            )
    # Next 4 hours: ONLY tenant_b is active (deployment active, tenant_a silent).
    notices = []
    for h in range(80, 84):
        t = base + timedelta(hours=h)
        notices.extend(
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
    notices.extend(engine.finish(base + timedelta(hours=84)))
    stopped = [n for n in notices if n.detector == "stopped" and n.namespace == "tenant_a"]
    assert len(stopped) == 1
    assert stopped[0].evidence
    # Every attached evidence ref must belong to tenant_a (prefix "a_"), never tenant_b ("b_").
    assert all(ref[1].startswith("a_") for ref in stopped[0].evidence)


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
                evidence_json, after_event, state, promoted_episode_uuid, promoted_at
            ) VALUES
                ('n_alarm', 'menhir', 'tool/recall', 'duration_ms', 'shift', 'shift_up',
                 ?, '2026-11-20T12:05:00+00:00', '{"median": 400}', '{"median": 100}',
                 '[["mcp_events","1"]]', NULL, 'OPEN', NULL, NULL),
                ('n_clear', 'menhir', 'tool/recall', 'duration_ms', 'shift', 'cleared',
                 ?, '2026-11-20T13:00:00+00:00', '{"median": 105}', '{"median": 100}',
                 '[["mcp_events","2"]]', NULL, 'OPEN', NULL, NULL)
            """,
            (onset, onset),
        )
        conn.commit()

        # Pass 1: ingest returns an idempotent replay of a FAILED episode -> must NOT mark PROMOTED,
        # and n_clear must stay OPEN (NOT SKIPPED!).
        res1 = promote_open_notices(
            conn,
            ingest_fn=lambda **kw: {
                "status": "idempotent_replay",
                "episode_status": "failed",
                "episode_id": "ep_bad",
            },
            allowed_sources={"mcp"},
            allowed_detectors={"shift"},
        )
        assert res1["promoted"] == 0
        assert res1["failed"] == 1
        assert res1["skipped"] == 0

        states1 = {
            r[0]: r[1]
            for r in conn.execute("SELECT notice_id, state FROM noticing_notices").fetchall()
        }
        assert states1 == {"n_alarm": "PROMOTING", "n_clear": "OPEN"}

        # Pass 2: ingest succeeds -> BOTH n_alarm and n_clear promote cleanly!
        calls: list[str] = []

        def _ok_ingest(**kw: object) -> dict[str, str]:
            calls.append(str(kw["idempotency_key"]))
            return {"status": "queued", "episode_id": f"ep_{len(calls)}"}

        res2 = promote_open_notices(
            conn,
            ingest_fn=_ok_ingest,
            allowed_sources={"mcp"},
            allowed_detectors={"shift"},
        )
        assert res2["promoted"] == 2
        assert res2["failed"] == 0
        assert res2["skipped"] == 0


def test_closed_digest_does_not_shrink_after_source_retention(tmp_path: Path) -> None:
    """Rebuilding at the same fold_version must not overwrite a closed week with smaller n_eff."""
    db_path = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db_path)
    wk = "2026-11-02T00:00:00+00:00"
    with contextlib.closing(connect_telemetry_db(db_path)) as conn:
        initialize_noticing_schema(conn)
        full_digest = DigestRecord(
            namespace="menhir",
            subject="tool/recall",
            signal="duration_ms",
            week_start=wk,
            kind="number",
            normal={"median": 50.0, "mad": 5.0},
            n_eff=200.0,
            notice_counts={"shift_up": 1},
            built_at="2026-11-10T00:00:00+00:00",
            fold_version=1,
            complete_window=True,
        )
        persist_noticing_rebuild(
            conn, baselines=[], states=[], notices=[], digests=[full_digest], fold_version=1
        )

        # Simulate source retention pruning half the week's rows -> rebuild produces n_eff=40.
        shrunk_digest = DigestRecord(
            namespace="menhir",
            subject="tool/recall",
            signal="duration_ms",
            week_start=wk,
            kind="number",
            normal={"median": 90.0, "mad": 20.0},
            n_eff=40.0,
            notice_counts={},
            built_at="2026-11-25T00:00:00+00:00",
            fold_version=1,
            complete_window=True,
        )
        persist_noticing_rebuild(
            conn, baselines=[], states=[], notices=[], digests=[shrunk_digest], fold_version=1
        )

        row = conn.execute(
            "SELECT n_eff, normal_json FROM noticing_digests WHERE week_start = ?",
            (wk,),
        ).fetchone()
        assert row is not None
        assert float(row[0]) == 200.0
        assert json.loads(row[1])["median"] == 50.0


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
