"""Offline unit tests for menhir.services.noticing_promotion (P2)."""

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
    promote_open_notices,
    render_notice_memory_text,
    resolve_promotion_namespace,
)


def _notice(
    *,
    notice_id: str,
    kind: str,
    subject: str = "ci/archolith_menhir/tests/lint",
    signal: str = "duration_ms",
    namespace: str = "_deployment",
    detector: str = "shift",
    onset_at: datetime | None = None,
    noticed_at: datetime | None = None,
    after_event: str | None = None,
) -> Notice:
    base = onset_at or datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    return Notice(
        notice_id=notice_id,
        kind=kind,
        subject=subject,
        signal=signal,
        namespace=namespace,
        detector=detector,
        onset_at=base,
        noticed_at=noticed_at or base,
        observed={"median": 15000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", "100:200")],
        after_event=after_event,
    )


def test_deterministic_templates_and_namespace_resolution() -> None:
    alarm = _notice(notice_id="aaaa1111bbbb2222", kind="shift_up")
    cleared = _notice(
        notice_id="cccc3333dddd4444",
        kind="cleared",
        noticed_at=datetime(2026, 11, 25, 18, 48, tzinfo=UTC),
    )

    alarm_txt = render_notice_memory_text(alarm.to_dict())
    cleared_txt = render_notice_memory_text(cleared.to_dict())
    assert "ci/archolith_menhir/tests/lint" in alarm_txt
    assert "notice_id=aaaa1111bbbb2222" in alarm_txt
    assert "returned to normal" in cleared_txt
    assert "notice_id=cccc3333dddd4444" in cleared_txt

    # Namespace rule: real namespace stays; _deployment -> agent-experience unless all refs match 1 ns.
    assert resolve_promotion_namespace({"namespace": "archolith", "evidence_json": "[]"}) == "archolith"
    assert resolve_promotion_namespace({"namespace": "_deployment", "evidence_json": "[]"}) == (
        DEPLOYMENT_EXPERIENCE_NAMESPACE
    )
    assert (
        resolve_promotion_namespace(
            {"namespace": "_deployment", "evidence_json": '[["llm_usage_events", "c1"], ["llm_usage_events", "c2"]]'},
            episode_namespace_lookup=lambda tbl, key: "archolith",
        )
        == "archolith"
    )
    # Mixed namespaces across evidence rows MUST fall back to agent-experience (never cross-contaminate).
    assert (
        resolve_promotion_namespace(
            {"namespace": "_deployment", "evidence_json": '[["llm_usage_events", "c1"], ["llm_usage_events", "c2"]]'},
            episode_namespace_lookup=lambda tbl, key: "ns_a" if key == "c1" else "ns_b",
        )
        == DEPLOYMENT_EXPERIENCE_NAMESPACE
    )


def test_promote_open_notices_two_step_idempotent_and_cleared_gating(tmp_path: Path) -> None:
    db = tmp_path / "promo.db"
    t0 = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    alarm = _notice(notice_id="1111111111111111", kind="shift_up", onset_at=t0, noticed_at=t0)
    cleared_for_alarm = _notice(
        notice_id="2222222222222222",
        kind="cleared",
        onset_at=t0,
        noticed_at=t0 + timedelta(hours=2),
    )
    orphan_cleared = _notice(
        notice_id="3333333333333333",
        kind="cleared",
        subject="tool/recall_memories",
        namespace="default",
        onset_at=t0 + timedelta(hours=1),
        noticed_at=t0 + timedelta(hours=3),
    )

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn,
            baselines=[],
            states=[],
            notices=[alarm, cleared_for_alarm, orphan_cleared],
        )

        calls: list[dict[str, Any]] = []

        def fake_ingest(**kwargs: Any) -> dict[str, str]:
            calls.append(kwargs)
            return {"episode_uuid": f"ep-{len(calls)}"}

        res1 = promote_open_notices(conn, ingest_fn=fake_ingest, store_only=True)
        assert res1 == {"promoted": 2, "skipped": 1}
        assert [c["idempotency_key"] for c in calls] == [
            "notice:1111111111111111",
            "notice:2222222222222222",
        ]
        assert all(c["store_only"] is True and c["role"] == "system" for c in calls)
        assert all(c["namespace"] == DEPLOYMENT_EXPERIENCE_NAMESPACE for c in calls)

        # Second pass is a no-op (already PROMOTED / SKIPPED).
        res2 = promote_open_notices(conn, ingest_fn=fake_ingest)
        assert res2 == {"promoted": 0, "skipped": 0}
        assert len(calls) == 2

        # Crash recovery: a row stuck in PROMOTING is retried with the same idempotency_key.
        conn.execute(
            "UPDATE noticing_notices SET state = 'PROMOTING', promoted_episode_uuid = NULL "
            "WHERE notice_id = '1111111111111111'"
        )
        conn.commit()
        res3 = promote_open_notices(conn, ingest_fn=fake_ingest)
        assert res3 == {"promoted": 1, "skipped": 0}
        assert calls[-1]["idempotency_key"] == "notice:1111111111111111"
