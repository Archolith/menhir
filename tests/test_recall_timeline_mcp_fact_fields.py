"""MCP recall_timeline must surface fact lifetime fields and history episode refs (S3.5.4/F06)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from menhir.mcp.tools.recall.recall_timeline import RecallTimelineTool


class _Backend:
    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result

    async def recall_timeline(self, **kwargs: Any) -> dict[str, Any]:
        return self._result


@pytest.mark.asyncio
async def test_expired_fact_and_history_episode_survive_mcp_render(monkeypatch) -> None:
    result = {
        "thread": "subject",
        "entries": [{
            "uuid": "ep-1", "recorded_at": "2026-01-01T00:00:00Z", "headline": "h",
            "facts": [
                {"fact": "old", "valid_at": "2026-01-01", "invalid_at": "2026-02-01",
                 "expired_at": "2026-02-02", "time_basis": "world"},
                {"fact": "live", "valid_at": "2026-01-01", "invalid_at": None,
                 "expired_at": None, "time_basis": None},
            ],
        }],
        "histories": [{
            "kind": "scalar", "view_uuid": "v", "label": "x", "total": 1, "offset": 0,
            "entries": [{"valid_at": "2026-01-01", "value": 1, "episode_uuid": "ep-1"},
                        {"valid_at": "2026-01-02", "value": 2}],
        }],
    }
    tool = RecallTimelineTool()
    monkeypatch.setattr(tool, "get_backend", lambda: _Backend(result))
    payload = json.loads(await tool.endpoint(subject="x"))
    old, live = payload["entries"][0]["facts"]
    assert old["invalid_at"] == "2026-02-01"
    assert old["expired_at"] == "2026-02-02"
    assert old["time_basis"] == "world"
    assert set(live) == {"fact", "valid_at"}
    he = payload["histories"][0]["entries"]
    assert he[0]["episode_uuid"] == "ep-1"
    assert "episode_uuid" not in he[1]
