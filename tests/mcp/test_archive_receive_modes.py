"""Archive uploads stay sealed and inert across receive-mode changes."""

import base64
import io
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools import registered_tools
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.tools.ingest import snapshot_staging as staging
from menhir.snapshot import extract_worker, promotion
from menhir.snapshot.bundler import build_plan, write_bundle
from menhir.snapshot.protocol import sha256_hex

pytestmark = pytest.mark.unit


@pytest.fixture
def archive(tmp_path: Path) -> bytes:
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "main.py").write_text("def example(): return 42\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "main.py"], check=True)
    output = io.BytesIO()
    write_bundle(build_plan(root), output)
    with zipfile.ZipFile(output) as bundle:
        assert "content/main.py" in bundle.namelist()
    return output.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "receive", "staging", "shadow", "write"])
async def test_archive_staging_stays_inert_when_mode_changes(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bytes
) -> None:
    env = staging.SNAPSHOT_RECEIVE_MODE_ENV
    monkeypatch.setenv(env, mode)
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        staging,
        "get_mcp_session",
        lambda: SimpleNamespace(user_id="operator", session_id="archive-test"),
    )
    assert tmp_path in staging._staging_root().parents

    forbidden = []
    for owner, name in (
        (zipfile.ZipFile, "__init__"),
        (BaseJsonTool, "get_backend"),
        (extract_worker, "run_extraction"),
        (promotion, "promote_snapshot"),
    ):
        trap = Mock(name=name, side_effect=AssertionError(f"staging called {name}"))
        monkeypatch.setattr(owner, name, trap)
        forbidden.append(trap)

    enabled = mode != "off"
    names = {tool.name for tool in registered_tools()}
    for tool in staging.SNAPSHOT_STAGING_TOOLS:
        assert (tool.name in names) == enabled

    begin = staging.BeginProjectSnapshotTool()
    put = staging.PutProjectSnapshotChunkTool()
    status = staging.GetProjectSnapshotStatusTool()
    abort = staging.AbortProjectSnapshotTool()
    start = {
        "project_key": "proj",
        "declared_bytes": len(archive),
        "chunk_bytes": len(archive),
    }
    upload_id = "0" * 32
    if enabled:
        upload_id = json.loads(await begin.endpoint(**start))["upload_id"]
    chunk = {
        "upload_id": upload_id,
        "index": 0,
        "data_b64": base64.b64encode(archive).decode("ascii"),
        "declared_len": len(archive),
        "digest": sha256_hex(archive),
    }
    if enabled:
        assert json.loads(await put.endpoint(**chunk))["state"] == "SEALED"
        result = json.loads(await status.endpoint(upload_id=upload_id))
        assert result["state"] == "SEALED"
        assert result["received_bytes"] == len(archive)

    # Existing tool instances must obey a live configuration change.
    monkeypatch.setenv(env, "off")
    for endpoint, args in (
        (begin.endpoint, start),
        (put.endpoint, chunk),
        (status.endpoint, {"upload_id": upload_id}),
        (abort.endpoint, {"upload_id": upload_id}),
    ):
        with pytest.raises(McpToolRefusal) as error:
            await endpoint(**args)
        assert error.value.code == "disabled"

    if enabled:
        monkeypatch.setenv(env, mode)
        assert (
            json.loads(await status.endpoint(upload_id=upload_id))["state"] == "SEALED"
        )
        assert (
            json.loads(await abort.endpoint(upload_id=upload_id))["state"] == "ABORTED"
        )
    else:
        assert not staging._staging_root().exists()
    for trap in forbidden:
        trap.assert_not_called()
