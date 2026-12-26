"""A server with a local checkout must not need the remote snapshot pipeline."""

from __future__ import annotations

import asyncio
import socket
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.infrastructure import scan_memory
from menhir.infrastructure.project_scanner import ProjectScanner, ProjectScanResult
from menhir.infrastructure.structure_write_fence import IdentityClaim
from menhir.services import project_identity_service
from menhir.services.project_ingest import execute_project_ingest


@pytest.mark.unit
async def test_local_ingest_passes_native_scan_directly_to_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "example"
    root.mkdir()
    (root / "app.py").write_text(
        'def run():\n    """Local documentation."""\n    return 1\n', encoding="utf-8",
    )
    monkeypatch.setenv("MENHIR_INGEST_ALLOWED_ROOTS", str(root))
    claim = IdentityClaim(project_id="local-id", root_key="key", generation=7, host="host")
    monkeypatch.setattr(project_identity_service, "settle_project_identity", lambda *a, **kw: (claim, None))
    graph = SimpleNamespace(
        get_project_root_path=Mock(return_value=None),
        get_structure_existing_names=Mock(return_value=[]),
        begin_structure_scan=Mock(return_value=11),
        get_function_folders=Mock(return_value=[]),
        write_project_structure=Mock(return_value={}),
        remote_structure_project_names=set,
    )
    provider = RuntimeProvider(SimpleNamespace(graph_adapter=graph), process_session=None)
    queue = AsyncMock(return_value={"episode_id": "local-episode"})
    monkeypatch.setattr(provider, "queue_episode", queue)

    native_scan = ProjectScanner.scan
    scans: list[ProjectScanResult] = []

    def record_scan(self: ProjectScanner, root: str | Path, name: str | None = None, **more: Any) -> ProjectScanResult:
        result = native_scan(self, root, name, **more)
        scans.append(result)
        return result

    monkeypatch.setattr(ProjectScanner, "scan", record_scan)
    for module in ("bundler", "upload_client", "observation", "observation_scan"):
        monkeypatch.setitem(sys.modules, f"menhir.snapshot.{module}", None)
    connect = Mock(side_effect=AssertionError("unexpected network connection"))
    scan_memory._scanner_rules()  # reads the installed parser versions, which opens Python's own zip; cached
    archive = Mock(side_effect=AssertionError("unexpected archive"))
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", archive)

    outcome = await execute_project_ingest(
        provider, path=str(root), name="example", force=True, session_id="s", user_id="u",
    )
    # The graph write is detached and may already have finished while queueing the episode.
    await asyncio.gather(*(task for task in asyncio.all_tasks() if task.get_name() == "menhir-ingest-example"))

    connect.assert_not_called()
    archive.assert_not_called()
    assert outcome.project_id == claim.project_id
    assert outcome.episode.episode_id == "local-episode"
    graph.begin_structure_scan.assert_called_once_with(claim)
    (scan,) = scans
    from menhir.infrastructure.structure_write_fence import WriteAttribution

    graph.write_project_structure.assert_called_once_with(
        scan, "s", "u", attribution=WriteAttribution(by="u", source="s", auth="self_declared")
    )
    assert graph.write_project_structure.call_args.args[0] is scan
    assert (scan.project_id, scan.identity_generation, scan.scan_generation) == ("local-id", 7, 11)
    assert [(s.name, s.docstring) for s in scan.symbols] == [("run", "Local documentation.")]
