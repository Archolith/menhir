"""Offline unit tests for menhir.infrastructure.telemetry.noticing_store (P1)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from menhir.domain.noticing import Notice
from menhir.infrastructure.telemetry.noticing_store import (
    BaselineRecord,
    DigestRecord,
    StateRecord,
    fetch_noticing_baselines,
    fetch_noticing_notices,
    initialize_noticing_schema,
    persist_noticing_rebuild,
    week_start_utc,
)


def _sample_notice(notice_id: str = "0123456789abcdef") -> Notice:
    ts = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    return Notice(
        notice_id=notice_id,
        kind="shift_up",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        namespace="_deployment",
        detector="shift",
        onset_at=ts,
        noticed_at=ts,
        observed={"median": 15000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", "100:200")],
        after_event=None,
    )


def test_schema_idempotent_notices_and_digests(tmp_path: Path) -> None:
    db = tmp_path / "noticing.db"
    ts = "2026-11-25T16:00:00+00:00"
    wk = week_start_utc(datetime(2026, 11, 25, 16, 0, tzinfo=UTC)).isoformat()
    assert wk == "2026-11-23T00:00:00+00:00"

    baseline = BaselineRecord(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        kind="number",
        normal={"median": 8000.0, "spread": 1482.6, "span_days": 5.0},
        n_eff=50.0,
        first_seen_at="2026-11-20T00:00:00+00:00",
        last_seen_at=ts,
        built_at=ts,
        source_cutoff={"mcp_events": "42"},
        fold_version=1,
    )
    state = StateRecord(
        key="_deployment|ci/archolith_menhir/tests/lint|duration_ms|shift|shift_up",
        state="ALERTED",
        alert_key="shift_up",
        onset_at=ts,
        last_notice_id="0123456789abcdef",
        last_notice_at=ts,
        magnitude=4.72,
        fold_version=1,
    )
    digest = DigestRecord(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        week_start=wk,
        kind="number",
        normal={"median": 8200.0, "spread": 1500.0},
        n_eff=40.0,
        notice_counts={"shift": 1},
        built_at=ts,
        fold_version=1,
    )

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        r1 = persist_noticing_rebuild(
            conn,
            baselines=[baseline],
            states=[state],
            notices=[_sample_notice()],
            digests=[digest],
            fold_version=1,
        )
        assert r1["baselines_written"] == 1
        assert r1["states_written"] == 1
        assert r1["notices_inserted"] == 1
        assert r1["digests_written"] == 1

        # Second write with same notice_id is idempotent (0 new notices inserted).
        r2 = persist_noticing_rebuild(
            conn,
            baselines=[baseline],
            states=[state],
            notices=[_sample_notice()],
            digests=[digest],
            fold_version=1,
        )
        assert r2["notices_inserted"] == 0

        assert len(fetch_noticing_baselines(conn, subject_prefix="ci/")) == 1
        assert len(fetch_noticing_notices(conn)) == 1


def test_fold_version_guard_prevents_downgrade(tmp_path: Path) -> None:
    db = tmp_path / "version.db"
    ts = "2026-11-25T16:00:00+00:00"
    v2_baseline = BaselineRecord(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        kind="number",
        normal={"median": 9999.0, "spread": 100.0},
        n_eff=60.0,
        first_seen_at=ts,
        last_seen_at=ts,
        built_at=ts,
        source_cutoff={},
        fold_version=2,
    )
    v1_baseline = BaselineRecord(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        kind="number",
        normal={"median": 1111.0, "spread": 100.0},
        n_eff=10.0,
        first_seen_at=ts,
        last_seen_at=ts,
        built_at=ts,
        source_cutoff={},
        fold_version=1,
    )

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(conn, baselines=[v2_baseline], states=[], notices=[], fold_version=2)
        persist_noticing_rebuild(conn, baselines=[v1_baseline], states=[], notices=[], fold_version=1)
        rows = fetch_noticing_baselines(conn)
        assert len(rows) == 1
        assert rows[0]["fold_version"] == 2
        assert json.loads(rows[0]["normal_json"])["median"] == 9999.0


def test_identifier_validation_rejects_free_text_and_urls(tmp_path: Path) -> None:
    db = tmp_path / "validate.db"
    ts = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)

        bad_subject = Notice(
            notice_id="0123456789abcdef",
            kind="novel",
            subject="https://secret.corp/path",
            signal="error_code",
            namespace="_deployment",
            detector="novel",
            onset_at=ts,
            noticed_at=ts,
            observed={"value": "err"},
            expected={"seen_count": 0},
            evidence=[("llm_usage_events", "c1")],
        )
        with pytest.raises(ValueError, match="subject"):
            persist_noticing_rebuild(conn, baselines=[], states=[], notices=[bad_subject])

        bad_after = Notice(
            notice_id="0123456789abcdef",
            kind="novel",
            subject="tool/query_structure",
            signal="error_kind",
            namespace="default",
            detector="novel",
            onset_at=ts,
            noticed_at=ts,
            observed={"value": "failed"},
            expected={"seen_count": 0},
            evidence=[("mcp_events", "1")],
            after_event="arbitrary free text prose",
        )
        with pytest.raises(ValueError, match="after_event"):
            persist_noticing_rebuild(conn, baselines=[], states=[], notices=[bad_after])

        # JSON leaf validation must reject prose with spaces and POSIX paths.
        bad_prose = Notice(
            notice_id="0123456789abcdef",
            kind="novel",
            subject="tool/query_structure",
            signal="error_kind",
            namespace="default",
            detector="novel",
            onset_at=ts,
            noticed_at=ts,
            observed={"value": "hello world prose"},
            expected={"seen_count": 0},
            evidence=[("mcp_events", "1")],
        )
        with pytest.raises(ValueError, match="observed_json"):
            persist_noticing_rebuild(conn, baselines=[], states=[], notices=[bad_prose])

        bad_path = BaselineRecord(
            namespace="default",
            subject="tool/query_structure",
            signal="duration_ms",
            kind="number",
            normal={"paths": ["/etc/passwd"]},
            n_eff=10.0,
            first_seen_at="2026-11-25T16:00:00+00:00",
            last_seen_at="2026-11-25T16:00:00+00:00",
            built_at="2026-11-25T16:00:00+00:00",
            source_cutoff={},
        )
        with pytest.raises(ValueError, match="normal_json"):
            persist_noticing_rebuild(conn, baselines=[bad_path], states=[], notices=[])


def test_rebuild_reconciles_expired_states_while_preserving_newer_fold_version(tmp_path: Path) -> None:
    db = tmp_path / "state_reconcile.db"
    ts = "2026-11-25T16:00:00+00:00"
    v1_state = StateRecord(
        key="_deployment|ci/archolith_menhir/tests/lint|duration_ms|shift|shift_up",
        state="ALERTED",
        alert_key="shift_up",
        onset_at=ts,
        last_notice_id="1111111111111111",
        last_notice_at=ts,
        magnitude=4.0,
        fold_version=1,
    )
    v2_state = StateRecord(
        key="_deployment|ci/archolith_menhir/tests/offline|duration_ms|shift|shift_up",
        state="ALERTED",
        alert_key="shift_up",
        onset_at=ts,
        last_notice_id="2222222222222222",
        last_notice_at=ts,
        magnitude=5.0,
        fold_version=2,
    )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(conn, baselines=[], states=[v1_state], notices=[], fold_version=1)
        persist_noticing_rebuild(conn, baselines=[], states=[v2_state], notices=[], fold_version=2)

        # Empty v1 rebuild reconciles expired v1 state while preserving v2 state.
        persist_noticing_rebuild(conn, baselines=[], states=[], notices=[], fold_version=1)
        keys = [r[0] for r in conn.execute("SELECT key FROM noticing_state").fetchall()]
        assert keys == [v2_state.key]
