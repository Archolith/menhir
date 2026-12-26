"""Unit tests for _feature_report assembly (parent rollups)."""

from __future__ import annotations

from unittest.mock import patch

from starlette.requests import Request

from menhir.explorer.app import TEMPLATES, _feature_report
from menhir.infrastructure.telemetry.store import McpTelemetryStore


def _fs_row(operation, kind="tool", total=10, successes=10, p50=100, p95=200,
            avg_result=500, calls_per_day=5.0):
    return {
        "operation": operation, "kind": kind, "total_calls": total,
        "successes": successes, "errors": total - successes,
        "success_rate_pct": round(successes / total * 100, 1) if total else 0.0,
        "calls_per_day": calls_per_day, "p50_ms": p50, "p95_ms": p95,
        "avg_result_size": avg_result, "avg_input_size": 10,
        "first_seen": "2026-07-01T00:00:00+00:00", "last_seen": "2026-07-03T00:00:00+00:00",
    }


def _run(feature_rows):
    with patch("menhir.explorer.explorer_app_helpers.telemetry_store") as store:
        store.fetch_feature_stats.return_value = feature_rows
        return _feature_report("all")


def test_empty_report_does_not_crash():
    rep = _run([])
    assert rep["total_functions"] == 0
    assert rep["total_calls"] == 0
    assert rep["parents"] == []
    assert rep["functions"] == []
    assert rep["window"] == "all"


def test_functions_tagged_with_parent():
    rows = [_fs_row("recall_memories"), _fs_row("add_memory")]
    rep = _run(rows)
    fns = {f["operation"]: f for f in rep["functions"]}
    assert fns["recall_memories"]["parent"] == "retrieve"
    assert fns["add_memory"]["parent"] == "write"


def test_parent_rollup_totals_success_and_typical_p50():
    # two retrieve functions with different call volumes
    rows = [_fs_row("recall_memories", total=10), _fs_row("read_flagged_memories", total=10)]
    rep = _run(rows)
    retrieve = {p["name"]: p for p in rep["parents"]}["retrieve"]
    assert retrieve["total_calls"] == 20
    assert retrieve["function_count"] == 2
    assert retrieve["success_rate_pct"] == 100.0
    assert retrieve["typical_p50_ms"] == 100


def test_parent_rollup_no_hit_rate_field():
    rep = _run([_fs_row("recall_memories")])
    p = rep["parents"][0]
    assert "hit_rate_pct" not in p
    assert "is_retrieval" not in p


def test_legacy_rate_recall_event_renders_under_other_without_rating_columns(tmp_path):
    """An old rate_recall event row still renders, grouped as "other", with no rating columns."""
    store = McpTelemetryStore(db_path=tmp_path / "telemetry.db")
    store.record(kind="tool", operation="rate_recall", started_at="2026-01-01T00:00:00Z",
                 completed_at="2026-01-01T00:00:01Z", duration_ms=1, success=True, error=None,
                 input_size=1, result_size=1, payload_preview="{}", namespace=None, node_uuid=None)
    with patch("menhir.explorer.explorer_app_helpers.telemetry_store", store):
        rep = _feature_report("all")
    assert {f["operation"]: f["parent"] for f in rep["functions"]}["rate_recall"] == "other"
    request = Request(
        {"type": "http", "method": "GET", "path": "/explorer/features", "headers": [], "query_string": b""}
    )
    response = TEMPLATES.TemplateResponse(request, "features.html", {"report": rep})
    html = response.body.decode()
    assert "rate_recall" in html
    assert "<span class='tag'>other</span>" in html
    assert "Usefulness" not in html
    assert "Rated" not in html
