"""Offline unit tests for P3 get_noticing_status service, REST route, MCP tool, and redaction."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from menhir.api.routes import noticing_status
from menhir.domain.noticing import Notice
from menhir.infrastructure.telemetry.noticing_store import (
    BaselineRecord,
    StateRecord,
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp import contracts
from menhir.mcp.contracts import ToolScope
from menhir.mcp.tools.ops.get_noticing_status import GetNoticingStatusTool
from menhir.services.noticing_status import (
    format_noticing_status,
    get_noticing_status_sync,
)


def test_noticing_status_disabled_and_missing_db(tmp_path: Path) -> None:
    disabled = get_noticing_status_sync(tmp_path / "missing.db", noticing_enabled=False)
    assert disabled["enabled"] is False
    assert disabled["baselines"] == []
    assert "disabled" in format_noticing_status(disabled).lower()

    empty = get_noticing_status_sync(tmp_path / "missing.db", noticing_enabled=True)
    assert empty["enabled"] is True
    assert empty["open_alarms"] == []


def test_noticing_status_recent_obs_evidence_count_and_pinned_redaction(tmp_path: Path) -> None:
    db = tmp_path / "status.db"
    store = McpTelemetryStore(db_path=db)
    store._ensure_ready()

    dt = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    ts = dt.isoformat()

    baselines = [
        BaselineRecord(
            namespace="_deployment",
            subject="ci/archolith_menhir/tests/lint",
            signal="duration_ms",
            kind="number",
            normal={"median": 8000.0, "spread": 1482.6},
            n_eff=50.0,
            first_seen_at=ts,
            last_seen_at=ts,
            built_at=ts,
            source_cutoff={},
        ),
        BaselineRecord(
            namespace="tenant_a",
            subject="tool/recall_memories",
            signal="duration_ms",
            kind="number",
            normal={"median": 250.0, "spread": 50.0},
            n_eff=30.0,
            first_seen_at=ts,
            last_seen_at=ts,
            built_at=ts,
            source_cutoff={},
        ),
        BaselineRecord(
            namespace="tenant_b",
            subject="tool/add_memory",
            signal="duration_ms",
            kind="number",
            normal={"median": 400.0, "spread": 60.0},
            n_eff=25.0,
            first_seen_at=ts,
            last_seen_at=ts,
            built_at=ts,
            source_cutoff={},
        ),
    ]
    states = [
        StateRecord(
            key="_deployment|ci/archolith_menhir/tests/lint|duration_ms|shift|shift_up",
            state="ALERTED",
            alert_key="shift_up",
            onset_at=ts,
            last_notice_id="1111111111111111",
            last_notice_at=ts,
            magnitude=4.72,
        ),
        StateRecord(
            key="tenant_a|tool/recall_memories|duration_ms|shift|shift_up",
            state="ALERTED",
            alert_key="shift_up",
            onset_at=ts,
            last_notice_id="2222222222222222",
            last_notice_at=ts,
            magnitude=3.8,
        ),
    ]
    alarm1 = Notice(
        notice_id="1111111111111111",
        kind="shift_up",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        namespace="_deployment",
        detector="shift",
        onset_at=dt,
        noticed_at=dt,
        observed={"median": 15000.0, "n": 3},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", "1:1"), ("ci_runs", "1:2"), ("ci_runs", "1:3")],
    )
    alarm2 = Notice(
        notice_id="2222222222222222",
        kind="shift_up",
        subject="tool/recall_memories",
        signal="duration_ms",
        namespace="tenant_a",
        detector="shift",
        onset_at=dt,
        noticed_at=dt,
        observed={"median": 900.0, "n": 2},
        expected={"median": 250.0, "spread": 50.0},
        evidence=[("mcp_events", "10"), ("mcp_events", "11")],
    )
    cleared_notice = Notice(
        notice_id="3333333333333333",
        kind="cleared",
        subject="ci/archolith_menhir/tests/lint",
        signal="duration_ms",
        namespace="_deployment",
        detector="shift",
        onset_at=dt,
        noticed_at=dt,
        observed={"median": 9000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", "1:4")],
    )

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(
            conn, baselines=baselines, states=states, notices=[alarm1, alarm2, cleared_notice]
        )
        # Insert a recent (within last 1h) mcp_events row for tenant_a.
        conn.execute(
            """
            INSERT INTO mcp_events (
                started_at, completed_at, duration_ms, operation, kind, success, namespace
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (dt - timedelta(minutes=15)).isoformat(),
                (dt - timedelta(minutes=15) + timedelta(milliseconds=310)).isoformat(),
                310,
                "recall_memories",
                "tool",
                1,
                "tenant_a",
            ),
        )
        conn.commit()

    unpinned = get_noticing_status_sync(db, noticing_enabled=True, now=dt)
    assert len(unpinned["baselines"]) == 3
    assert len(unpinned["open_alarms"]) == 2
    assert len(unpinned["recently_cleared"]) == 1

    # Verify alarm evidence counts and last-1h recent observation on baseline.
    by_notice = {a["last_notice_id"]: a for a in unpinned["open_alarms"]}
    assert by_notice["1111111111111111"]["evidence_count"] == 3
    assert by_notice["2222222222222222"]["evidence_count"] == 2
    tenant_a_base = next(b for b in unpinned["baselines"] if b["namespace"] == "tenant_a")
    assert tenant_a_base["recent"] == {"n_1h": 1, "median": 310.0, "latest": 310.0}

    rendered = format_noticing_status(unpinned)
    assert "evidence=3" in rendered
    assert "recent_1h=" in rendered

    # Pinned caller (tenant_a) sees ONLY tenant_a -- _deployment and tenant_b are hidden.
    pinned = get_noticing_status_sync(
        db,
        namespace="_deployment",
        caller_pinned_namespace="tenant_a",
        noticing_enabled=True,
        now=dt,
    )
    assert pinned["scope"] == "tenant_a"
    assert [b["namespace"] for b in pinned["baselines"]] == ["tenant_a"]
    assert [a["namespace"] for a in pinned["open_alarms"]] == ["tenant_a"]
    assert pinned["recently_cleared"] == []


def test_rest_route_reads_built_settings_and_namespace_precedence(monkeypatch, tmp_path: Path) -> None:
    db = tmp_path / "rest.db"
    store = McpTelemetryStore(db_path=db)
    store._ensure_ready()
    monkeypatch.setattr("menhir.services.noticing_status.default_telemetry_db_path", lambda: db)

    # Real RuntimeContext shape exposes settings on runtime_ctx.built.settings.
    fake_runtime_ctx = SimpleNamespace(
        built=SimpleNamespace(settings=SimpleNamespace(noticing_enabled=True))
    )
    fake_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(runtime_ctx=fake_runtime_ctx)),
        headers={"X-Menhir-Namespace": "header_ns"},
        state=SimpleNamespace(),
    )

    # Unpinned caller: query param takes precedence over header, and enabled is True.
    monkeypatch.setattr(contracts, "get_pinned_namespace", lambda: None)
    res_unpinned = asyncio.run(
        noticing_status(fake_request, subject_prefix="", namespace="query_ns")
    )
    assert res_unpinned["enabled"] is True
    assert res_unpinned["scope"] == "query_ns"

    # Pinned caller: server-side pin overrides both query param and header.
    monkeypatch.setattr(contracts, "get_pinned_namespace", lambda: "pinned_ns")
    res_pinned = asyncio.run(
        noticing_status(fake_request, subject_prefix="", namespace="query_ns")
    )
    assert res_pinned["enabled"] is True
    assert res_pinned["scope"] == "pinned_ns"


def test_mcp_tool_contract_metadata() -> None:
    assert GetNoticingStatusTool.name == "get_noticing_status"
    assert GetNoticingStatusTool.scope == ToolScope.NAMESPACED
    assert GetNoticingStatusTool.required_tier == "readonly"
    assert GetNoticingStatusTool.read_only_hint is True
    assert GetNoticingStatusTool.destructive_hint is False
