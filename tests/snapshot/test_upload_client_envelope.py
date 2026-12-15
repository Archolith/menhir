"""Real _call envelope handling, driven through the lowest HTTP opener only.

No stub of _call: the fake opener returns JSON-RPC bodies built from real
McpToolRefusal error_result envelopes, so server codes must surface verbatim.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import ProjectScanResult
from menhir.mcp.tools.ingest.observation_staging import BeginProjectObservationTool
from menhir.mcp.tools.ingest.snapshot_staging import BeginProjectSnapshotTool
from menhir.snapshot.observation import encode_observation, observation_contract
from menhir.snapshot.upload_client import (
    ObservationUploader,
    SnapshotUploader,
    SnapshotUploadError,
)

Handler = Callable[[str, dict[str, Any]], dict[str, Any]]


class _FakeOpener:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: Any, *, timeout: float) -> io.BytesIO:
        body = json.loads(request.data.decode("utf-8"))
        tool = body["params"]["name"]
        args = body["params"]["arguments"]
        self.calls.append((tool, args))
        return io.BytesIO(json.dumps(self.handler(tool, args)).encode("utf-8"))

    @property
    def tools(self) -> list[str]:
        return [tool for tool, _args in self.calls]


def _success(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
    }


def _error_body(tool: Any, code: str, message: str) -> dict[str, Any]:
    result = tool.error_result(code, message, None, True)
    dumped = result.model_dump(by_alias=True, exclude_none=True)
    return {"jsonrpc": "2.0", "id": 1, "result": dumped}


def _payload() -> bytes:
    return encode_observation(ProjectScanResult("name", "/private", "unknown", "secret"))


def _install(monkeypatch: pytest.MonkeyPatch, opener: _FakeOpener) -> None:
    monkeypatch.setattr("menhir.snapshot.upload_client._open_no_redirect", opener)


def test_observation_refusal_surfaces_server_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = _FakeOpener(
        lambda tool, args: _error_body(
            BeginProjectObservationTool(),
            "observation.scanner_version",
            "Server expects scanner 99.",
        )
    )
    _install(monkeypatch, opener)
    client = ObservationUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload_bytes(
            _payload(),
            project_key="project-1",
            host_label="client",
            root_path="/private",
            scan_started_at=1_000_000_000_000,
        )
    assert refused.value.code == "observation.scanner_version"
    assert "Server expects scanner 99" in str(refused.value)
    assert opener.tools == ["begin_project_observation"]
    contract = observation_contract()
    begin_args = opener.calls[0][1]
    assert begin_args["schema"] == contract["schema"]
    assert begin_args["scanner"] == contract["scanner"]
    assert begin_args["policy"] == contract["policy"]
    assert begin_args["languages"] == contract["languages"]
    assert begin_args["host_label"] == "client"
    assert begin_args["root_path"] == "/private"
    assert begin_args["scan_started_at"] == 1_000_000_000_000
    assert "name" not in begin_args


def test_archive_refusal_surfaces_server_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"archive")
    opener = _FakeOpener(
        lambda tool, args: _error_body(
            BeginProjectSnapshotTool(),
            "snapshot.upload.too_many_for_principal",
            "too many uploads",
        )
    )
    _install(monkeypatch, opener)
    client = SnapshotUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload(archive, project_key="archive", chunk_bytes=1234)
    assert refused.value.code == "snapshot.upload.too_many_for_principal"
    assert "too many uploads" in str(refused.value)
    assert opener.tools == ["begin_project_snapshot"]


def test_archive_size_rejection_retries_with_server_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"archive")
    begins = 0

    def handler(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        nonlocal begins
        if tool == "begin_project_snapshot":
            begins += 1
            if begins == 1:
                return _error_body(
                    BeginProjectSnapshotTool(),
                    "snapshot.upload.declared_size_rejected",
                    "chunk size too large",
                )
            return _success(
                {"ok": True, "upload_id": "archive-1", "chunk_bytes": 4, "total_chunks": 2}
            )
        if tool == "put_project_snapshot_chunk":
            return _success({"ok": True})
        if tool == "get_project_snapshot_status":
            return _success({"ok": True, "state": "SEALED"})
        assert tool == "abort_project_snapshot"
        return _success({"ok": True})

    opener = _FakeOpener(handler)
    _install(monkeypatch, opener)
    client = SnapshotUploader("https://example.invalid", auth_key="test")
    result = client.upload(archive, project_key="archive", chunk_bytes=1234)
    assert result.state == "SEALED"
    assert begins == 2
    begin_args = [args for tool, args in opener.calls if tool == "begin_project_snapshot"]
    assert begin_args[0]["chunk_bytes"] == 1234
    assert begin_args[1]["chunk_bytes"] is None


def test_json_rpc_error_stays_tool_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _FakeOpener(
        lambda tool, args: {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "Method not found"},
        }
    )
    _install(monkeypatch, opener)
    client = ObservationUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload_bytes(_payload(), project_key="project-1", host_label="client", root_path="/work/p", scan_started_at=1)
    assert refused.value.code == "sync.server.tool_unavailable"
    assert "Method not found" in str(refused.value)


def test_is_error_non_json_text_stays_tool_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = _FakeOpener(
        lambda tool, args: {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "No such tool"}],
                "isError": True,
            },
        }
    )
    _install(monkeypatch, opener)
    client = ObservationUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload_bytes(_payload(), project_key="project-1", host_label="client", root_path="/work/p", scan_started_at=1)
    assert refused.value.code == "sync.server.tool_unavailable"


def test_is_error_structured_content_only_surfaces_server_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        body = _error_body(
            BeginProjectObservationTool(),
            "observation.policy_version",
            "Server expects policy 99.",
        )
        body["result"]["content"] = [{"type": "text", "text": "refused"}]
        return body

    opener = _FakeOpener(handler)
    _install(monkeypatch, opener)
    client = ObservationUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload_bytes(_payload(), project_key="project-1", host_label="client", root_path="/work/p", scan_started_at=1)
    assert refused.value.code == "observation.policy_version"
    assert "Server expects policy 99" in str(refused.value)


def test_archive_final_status_failure_does_not_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"archive")

    def handler(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "begin_project_snapshot":
            return _success(
                {"ok": True, "upload_id": "archive-1", "chunk_bytes": 4, "total_chunks": 2}
            )
        if tool == "put_project_snapshot_chunk":
            return _success({"ok": True})
        if tool == "get_project_snapshot_status":
            return _error_body(
                BeginProjectSnapshotTool(),
                "snapshot.upload.not_found",
                "status unavailable",
            )
        assert tool == "abort_project_snapshot"
        return _success({"ok": True})

    opener = _FakeOpener(handler)
    _install(monkeypatch, opener)
    client = SnapshotUploader("https://example.invalid", auth_key="test")
    with pytest.raises(SnapshotUploadError) as refused:
        client.upload(archive, project_key="archive")
    assert refused.value.code == "snapshot.upload.not_found"
    assert opener.tools.count("put_project_snapshot_chunk") == 2
    assert "abort_project_snapshot" not in opener.tools
