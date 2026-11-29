"""Offline unit tests for P3 get_noticing_status service, MCP tool, and pinned-caller redaction."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from menhir.domain.noticing import Notice
from menhir.infrastructure.telemetry.noticing_store import (
    BaselineRecord,
    StateRecord,
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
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


def test_noticing_status_output_and_pinned_caller_redaction(tmp_path: Path) -> None:
    db = tmp_path / "status.db"
    ts = "2026-11-25T16:00:00+00:00"
    dt = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)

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
        evidence=[("ci_runs", "1:2")],
    )

    with contextlib.closing(sqlite3.connect(db)) as conn:
        initialize_noticing_schema(conn)
        persist_noticing_rebuild(conn, baselines=baselines, states=states, notices=[cleared_notice])

    # Unpinned operator sees everything, including _deployment and recently cleared.
    unpinned = get_noticing_status_sync(db, noticing_enabled=True)
    assert len(unpinned["baselines"]) == 3
    assert len(unpinned["open_alarms"]) == 2
    assert len(unpinned["recently_cleared"]) == 1
    rendered = format_noticing_status(unpinned)
    assert "ci/archolith_menhir/tests/lint" in rendered
    assert "Open alarms (2)" in rendered

    # Subject prefix filter works.
    ci_only = get_noticing_status_sync(db, subject_prefix="ci/", noticing_enabled=True)
    assert [b["subject"] for b in ci_only["baselines"]] == ["ci/archolith_menhir/tests/lint"]

    # Pinned caller (tenant_a) sees ONLY tenant_a -- _deployment and tenant_b are hidden,
    # even if the caller explicitly requests another namespace.
    pinned = get_noticing_status_sync(
        db,
        namespace="_deployment",
        caller_pinned_namespace="tenant_a",
        noticing_enabled=True,
    )
    assert pinned["scope"] == "tenant_a"
    assert [b["namespace"] for b in pinned["baselines"]] == ["tenant_a"]
    assert [a["namespace"] for a in pinned["open_alarms"]] == ["tenant_a"]
    assert pinned["recently_cleared"] == []


def test_mcp_tool_contract_metadata() -> None:
    assert GetNoticingStatusTool.name == "get_noticing_status"
    assert GetNoticingStatusTool.scope == ToolScope.NAMESPACED
    assert GetNoticingStatusTool.required_tier == "readonly"
    assert GetNoticingStatusTool.read_only_hint is True
    assert GetNoticingStatusTool.destructive_hint is False
