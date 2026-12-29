"""Exercise plain sync through the registered archive tools with in-process transport."""

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from menhir.cli import app
from menhir.mcp.tools import registered_tools
from menhir.mcp.tools.ingest import snapshot_staging as staging
from menhir.snapshot.upload_client import SnapshotUploader


@pytest.mark.unit
def test_plain_sync_reports_sealed_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "example.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "example.py"], check=True)
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-operator")
    monkeypatch.setenv(staging.SNAPSHOT_RECEIVE_MODE_ENV, "write")
    monkeypatch.setattr(
        staging,
        "get_mcp_session",
        lambda: SimpleNamespace(user_id="test", session_id="test"),
    )
    assert tmp_path in staging._staging_root().parents
    tools = {
        t.name: t for t in registered_tools() if t in staging.SNAPSHOT_STAGING_TOOLS
    }
    calls = []

    def dispatch(
        _self: SnapshotUploader, name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append(name)
        return json.loads(asyncio.run(tools[name]().endpoint(**args)))

    monkeypatch.setattr(SnapshotUploader, "_call", dispatch)
    result = CliRunner().invoke(app, ["sync", str(repo)])
    assert result.exit_code == 0, result.output
    assert calls == [
        "begin_project_snapshot",
        "put_project_snapshot_chunk",
        "get_project_snapshot_status",
    ]
    assert "SEALED" in result.output
    assert "ZIP unopened and the graph unchanged" in result.output
