"""Offline unit tests for menhir.services.noticing_promotion (P2)."""

from __future__ import annotations

import asyncio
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
    promote_open_notices_async,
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


def test_deterministic_templates_parent_id_and_namespace_resolution() -> None:
    alarm = _notice(notice_id="aaaa1111bbbb2222", kind="shift_up")
    cleared = _notice(
        notice_id="cccc3333dddd4444",
        kind="cleared",
        noticed_at=datetime(2026, 11, 25, 18, 48, tzinfo=UTC),
    )
    adapted = _notice(
        notice_id="eeee5555ffff6666",
        kind="adapted",
        noticed_at=datetime(2026, 11, 26, 16, 0, tzinfo=UTC),
    )

    alarm_txt = render_notice_memory_text(alarm.to_dict())
    cleared_txt = render_notice_memory_text(cleared.to_dict(), parent_notice_id=alarm.notice_id)
    adapted_txt = render_notice_memory_text(adapted.to_dict(), parent_notice_id=alarm.notice_id)
    assert "ci/archolith_menhir/tests/lint" in alarm_txt
    assert "notice_id=aaaa1111bbbb2222" in alarm_txt
    assert "returned to normal" in cleared_txt
    assert "alarm notice_id=aaaa1111bbbb2222" in cleared_txt
    assert "notice_id=cccc3333dddd4444" in cleared_txt
    assert "alarm notice_id=aaaa1111bbbb2222" in adapted_txt
    assert "adapted to a new normal" in adapted_txt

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
    assert (
        resolve_promotion_namespace(
            {"namespace": "_deployment", "evidence_json": '[["llm_usage_events", "c1"], ["llm_usage_events", "c2"]]'},
            episode_namespace_lookup=lambda tbl, key: "ns_a" if key == "c1" else "ns_b",
        )
        == DEPLOYMENT_EXPERIENCE_NAMESPACE
    )


def test_promote_open_notices_allowlist_failed_ingest_and_followups(tmp_path: Path) -> None:
    db = tmp_path / "promo.db"
    t0 = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    alarm = _notice(notice_id="1111111111111111", kind="shift_up", onset_at=t0, noticed_at=t0)
    adapted_for_alarm = _notice(
        notice_id="2222222222222222",
        kind="adapted",
        onset_at=t0,
        noticed_at=t0 + timedelta(hours=24),
    )
    cleared_for_alarm = _notice(
        notice_id="3333333333333333",
        kind="cleared",
        onset_at=t0,
        noticed_at=t0 + timedelta(hours=26),
    )
    orphan_cleared = _notice(
        notice_id="4444444444444444",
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
            notices=[alarm, adapted_for_alarm, cleared_for_alarm, orphan_cleared],
        )

        # Empty allowlist fails closed (nothing promoted or skipped).
        empty_res = promote_open_notices(
            conn,
            ingest_fn=lambda **kw: {"status": "queued", "episode_id": "00000000-0000-4000-8000-000000000000"},
            allowed_sources=(),
            allowed_detectors=("shift",),
        )
        assert empty_res == {"promoted": 0, "skipped": 0, "failed": 0}

        # Unacknowledged ingest (no episode id) MUST leave notice in PROMOTING (retryable), never PROMOTED.
        fail_res = promote_open_notices(
            conn,
            ingest_fn=lambda **kw: {"status": "queued", "episode_id": None},
            allowed_sources=("ci",),
            allowed_detectors=("shift",),
        )
        assert fail_res["promoted"] == 0
        assert fail_res["failed"] == 1
        row_state = conn.execute(
            "SELECT state, promoted_episode_uuid FROM noticing_notices WHERE notice_id = '1111111111111111'"
        ).fetchone()
        assert tuple(row_state) == ("PROMOTING", None)

        # Reset skipped follow-ups to OPEN so we can test full promotion with accepted intake ack.
        conn.execute("UPDATE noticing_notices SET state = 'OPEN' WHERE state = 'SKIPPED'")
        conn.commit()

        calls: list[dict[str, Any]] = []

        def accepted_ingest(**kwargs: Any) -> dict[str, str]:
            calls.append(kwargs)
            return {"status": "queued", "episode_id": f"00000000-0000-4000-8000-{len(calls):012d}"}

        res = promote_open_notices(
            conn,
            ingest_fn=accepted_ingest,
            allowed_sources=("ci", "mcp"),
            allowed_detectors=("shift",),
            store_only=True,
        )
        assert res == {"promoted": 3, "skipped": 1, "failed": 0}
        assert [c["idempotency_key"] for c in calls] == [
            "notice:1111111111111111",
            "notice:2222222222222222",
            "notice:3333333333333333",
        ]
        # Both adapted and cleared follow-ups reference the parent alarm's notice_id.
        assert "alarm notice_id=1111111111111111" in calls[1]["text"]
        assert "alarm notice_id=1111111111111111" in calls[2]["text"]


def test_promote_open_notices_async_runtime_integration(tmp_path: Path) -> None:
    db = tmp_path / "promo_async.db"
    t0 = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    alarm = _notice(notice_id="9999999999999999", kind="shift_up", onset_at=t0, noticed_at=t0)

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(conn, baselines=[], states=[], notices=[alarm])

    async_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_queue_episode(text: str, **kwargs: Any) -> dict[str, Any]:
        async_calls.append((text, kwargs))
        return {"status": "queued", "episode_id": "00000000-0000-4000-8000-000000000001"}

    res = asyncio.run(
        promote_open_notices_async(
            db,
            queue_episode=fake_queue_episode,
            allowed_sources=("ci",),
            allowed_detectors=("shift",),
        )
    )
    assert res == {"promoted": 1, "skipped": 0, "failed": 0}
    assert len(async_calls) == 1
    _, kw = async_calls[0]
    assert kw["user_id"] == "menhir-noticing"
    assert kw["session_id"] == "noticing-promotion"
    assert kw["source"] == "noticing"
    assert kw["role"] == "system"
    assert kw["store_only"] is True
    assert kw["idempotency_key"] == "notice:9999999999999999"
