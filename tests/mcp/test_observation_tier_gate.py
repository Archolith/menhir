"""P4 tier gate: the five observation tools are agent tier; snapshot staging and hosting stay operator.

Exercises the real `execute` gate (`mcp/contracts_tool.py`), not just the class attribute, so a
regression that leaves the attribute right but the gate wrong still fails.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.request_context import bind_request_tier, reset_request_tier
from menhir.mcp.tools.ingest import snapshot_staging
from menhir.mcp.tools.ingest.ingest_project import HostRepositoryTool, UnhostRepositoryTool
from menhir.mcp.tools.ingest.observation_staging import (
    AbortProjectObservationTool,
    ApplyProjectObservationTool,
    BeginProjectObservationTool,
    GetProjectObservationStatusTool,
    PutProjectObservationChunkTool,
)
from menhir.snapshot.observation import observation_contract

pytestmark = pytest.mark.unit

_BOGUS_ID = "0" * 32


@pytest.fixture(autouse=True)
def _receive_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "receive")
    monkeypatch.setattr(
        snapshot_staging, "get_mcp_session", lambda: SimpleNamespace(user_id="agent-1")
    )


def _run(tool: Any, tier: str, **kwargs: Any) -> str:
    token = bind_request_tier(tier)
    try:
        try:
            return str(asyncio.run(tool.execute(**kwargs)))
        except Exception as exc:  # a refusal raised by the tool body still means the gate admitted
            return f"{type(exc).__name__}: {exc}"
    finally:
        reset_request_tier(token)


def _observation_calls() -> list[tuple[Any, dict[str, Any]]]:
    contract = observation_contract()
    return [
        (
            BeginProjectObservationTool(),
            {
                "project_key": "demo",
                "declared_bytes": 10,
                "schema": contract["schema"],
                "scanner": contract["scanner"],
                "policy": contract["policy"],
                "languages": contract["languages"],
                "host_label": "h",
                "root_path": "/srv/demo",
                "scan_started_at": 1_700_000_000_000_000_000,
            },
        ),
        (
            PutProjectObservationChunkTool(),
            {"upload_id": _BOGUS_ID, "index": 0, "data_b64": "AA==", "declared_len": 1, "digest": "0" * 64},
        ),
        (GetProjectObservationStatusTool(), {"upload_id": _BOGUS_ID}),
        (AbortProjectObservationTool(), {"upload_id": _BOGUS_ID}),
        (ApplyProjectObservationTool(), {"upload_id": _BOGUS_ID}),
    ]


def test_agent_tier_passes_the_gate_on_all_five_observation_tools() -> None:
    for tool, kwargs in _observation_calls():
        result = _run(tool, "agent", **kwargs)
        assert "cannot invoke" not in result, (tool.name, result)


def test_operator_tier_still_passes_the_gate() -> None:
    for tool, kwargs in _observation_calls():
        assert "cannot invoke" not in _run(tool, "operator", **kwargs), tool.name


def test_readonly_tier_is_refused_on_all_five_observation_tools() -> None:
    for tool, kwargs in _observation_calls():
        result = _run(tool, "readonly", **kwargs)
        assert "cannot invoke" in result and "agent" in result, (tool.name, result)


def test_snapshot_staging_tools_still_refuse_agent() -> None:
    for tool in (
        snapshot_staging.BeginProjectSnapshotTool(),
        snapshot_staging.PutProjectSnapshotChunkTool(),
        snapshot_staging.GetProjectSnapshotStatusTool(),
        snapshot_staging.AbortProjectSnapshotTool(),
    ):
        result = _run(tool, "agent", upload_id=_BOGUS_ID)
        assert "cannot invoke" in result and "operator" in result, (tool.name, result)


def test_a_principal_bytes_refusal_keeps_its_stable_code_at_the_tool_layer() -> None:
    from menhir.snapshot.receive import ERR_PRINCIPAL_BYTES, ReceiveError

    refusal = BeginProjectObservationTool()._refuse(  # noqa: SLF001
        ReceiveError(ERR_PRINCIPAL_BYTES, "held bytes")
    )
    assert refusal.code == "snapshot.upload.staged_bytes_for_principal"


def test_host_and_unhost_still_refuse_agent() -> None:
    for tool in (HostRepositoryTool(), UnhostRepositoryTool()):
        result = _run(tool, "agent", remote_url="https://example.invalid/x.git")
        assert "cannot invoke" in result and "operator" in result, (tool.name, result)
