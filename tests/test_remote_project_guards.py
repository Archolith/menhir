"""Tests for remote-project guards in watcher, rescan and ingest paths."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from menhir.core.backend_runtime_data_ops_ingest import IngestScanMixin
from menhir.core.backend_runtime_data_ops_structure import StructureOpsMixin
from menhir.domain.project_identity import ProjectIdentityRefused
from menhir.infrastructure.graph_backend import build_graph_backend


def _legacy_identity_file(root, project_id: str) -> None:
    """A `.agent/project-id` as earlier Menhir versions left it; Menhir now only reads these."""
    path = Path(root) / ".agent" / "project-id"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "project_id": project_id}), encoding="utf-8")


@dataclass
class _StubGraphAdapter:
    """Minimal graph adapter stub, in the style of test_structure_watcher."""

    _projects: list[dict[str, str]] = field(default_factory=list)
    _fingerprints: dict[str, str] = field(default_factory=dict)
    _write_calls: list[tuple[str, str, str]] = field(default_factory=list)
    _remote_names: set[str] = field(default_factory=set)

    @property
    def backend(self):
        return build_graph_backend(self.neo4j)

    @property
    def neo4j(self):
        projects = self._projects

        class _Neo4j:
            @staticmethod
            def execute(cypher, params=None):
                if "MATCH (p:ProjectIdentity)" in cypher and "RETURN p.project_id AS id, " in cypher:
                    exclude = (params or {}).get("project_id")
                    rows = [
                        {
                            "id": f"id-{p['name']}",
                            "root": p.get("root_path", ""),
                            "root_key": None,
                        }
                        for p in projects
                    ]
                    return [r for r in rows if r["id"] != exclude]
                if "MERGE (p:ProjectIdentity" in cypher:
                    return [{"bound_root": (params or {}).get("root_path"), "state": "bound",
                             "bound_host": (params or {}).get("host"),
                             "root_key": (params or {}).get("root_key")}]
                return []

        return _Neo4j()

    def remote_structure_project_names(self) -> set[str]:
        return set(self._remote_names)

    def list_structure_projects(self) -> list[dict[str, str]]:
        return self._projects

    def get_scan_fingerprint(
        self, project_name: str, *, project_id: str | None = None
    ) -> str | None:
        return self._fingerprints.get(project_name)

    def get_project_root_path(self, project_name: str) -> str | None:
        for proj in self._projects:
            if proj.get("name") == project_name:
                return proj.get("root_path", "")
        return None

    def describe_active_writers(self, project_id: str) -> list[dict[str, object]]:
        return []

    def get_scan_folders(self, project_id: str) -> dict[str, list[str]]:
        return {}

    def begin_structure_scan(self, claim: object) -> int:
        return 1

    def refresh_indexed_binding(self, *args: object, **kwargs: object) -> bool:
        return False

    def write_project_structure(self, scan: object, session_id: str, user_id: str, **_: object) -> dict[str, int]:
        self._write_calls.append((getattr(scan, "name", ""), session_id, user_id))
        return {"entities": 5, "edges": 3}

    def write_document(self, *args: object, **kwargs: object) -> object:
        return None


@dataclass
class _FakeScan:
    name: str = "test-project"
    scan_fingerprint: str = "new-fp-abc"


@pytest.fixture(autouse=True)
def _redirect_project_index(tmp_path):
    """Prevent tests from overwriting the real project-index.json."""
    fake_path = tmp_path / "project-index.json"
    with patch("menhir.services.scheduler_tasks_telemetry._PROJECT_INDEX_PATH", fake_path):
        yield fake_path


class TestWatcherRemoteGuard:
    async def test_remote_project_skipped_local_still_scanned(self, tmp_path):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        remote_dir = tmp_path / "remote-proj"
        remote_dir.mkdir()
        (remote_dir / "main.py").write_text("print('remote')")

        local_dir = tmp_path / "local-proj"
        local_dir.mkdir()
        (local_dir / "main.py").write_text("print('hello')")
        _legacy_identity_file(local_dir, "id-local-proj")

        adapter = _StubGraphAdapter(
            _projects=[
                {"name": "remote-proj", "root_path": str(remote_dir)},
                {"name": "local-proj", "root_path": str(local_dir)},
            ],
            _fingerprints={"local-proj": "old-fp"},
            _remote_names={"remote-proj"},
        )

        fake_scan = _FakeScan(name="local-proj", scan_fingerprint="new-fp")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        details = {d["project"]: d["status"] for d in result["details"]}
        assert details["remote-proj"] == "remote"
        assert details["local-proj"] == "refreshed"
        assert result["projects_known"] == 2
        assert result["scanned"] == 1
        assert result["skipped"] == 1
        assert result["errors"] == 0
        assert MockScanner.return_value.scan.call_count == 1
        assert MockScanner.return_value.scan.call_args[0][1] == "local-proj"
        assert adapter._write_calls == [("local-proj", "watcher", "system")]


class _NoRemoteLookupAdapter:
    """An adapter that cannot say which projects are remote (no such method)."""

    _write_calls: list = []

    def list_structure_projects(self):
        return [{"name": "a", "root_path": "/client/a"}, {"name": "b", "root_path": "/client/b"}]


class TestRemoteLookupUnavailableFailsClosed:
    async def test_watcher_touches_nothing_and_reports_every_project(self):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        def _boom(*_a, **_k):
            raise AssertionError("disk or git must not be touched")

        with (
            patch("menhir.infrastructure.repo_topology.classify_root", _boom),
            patch("menhir.infrastructure.project_scanner.ProjectScanner", _boom),
            patch("menhir.infrastructure.repo_topology.read_origin", _boom, create=True),
            patch("os.path.isdir", _boom),
        ):
            result = await refresh_structure_graphs(_NoRemoteLookupAdapter())

        assert result["projects_known"] == 2
        assert result["scanned"] == 0
        assert result["errors"] == 2
        assert [d["status"] for d in result["details"]] == ["remote_check_unavailable"] * 2

    async def test_scan_and_write_project_refuses(self, tmp_path):
        ops = IngestScanMixin()
        ops.built = SimpleNamespace(graph_adapter=_NoRemoteLookupAdapter())
        with pytest.raises(ProjectIdentityRefused, match="cannot list remote-bound"):
            await ops.scan_and_write_project(
                str(tmp_path), name="a", force=False, session_id="s", user_id="u"
            )

    async def test_ingest_document_refuses(self, tmp_path):
        doc = tmp_path / "doc.txt"
        doc.write_text("x")
        ops = IngestScanMixin()
        ops.built = SimpleNamespace(graph_adapter=_NoRemoteLookupAdapter())
        with pytest.raises(ProjectIdentityRefused, match="cannot list remote-bound"):
            await ops.ingest_document(str(doc), project="a", session_id="s", user_id="u")

    async def test_deprecated_writer_refuses(self):
        ops = StructureOpsMixin()
        ops.built = SimpleNamespace(graph_adapter=_NoRemoteLookupAdapter())
        with pytest.raises(ProjectIdentityRefused, match="cannot list remote-bound"):
            await ops.write_project_structure({"name": "a"}, session_id="s", user_id="u")

    async def test_symbol_rescan_returns_without_scanning(self, tmp_path):
        ops = StructureOpsMixin()
        ops.built = SimpleNamespace(graph_adapter=_NoRemoteLookupAdapter())
        with patch("menhir.infrastructure.project_scanner.ProjectScanner") as scanner:
            await ops._background_symbol_rescan(str(tmp_path), "a", "s", "u", tier="operator")
        scanner.assert_not_called()


class TestBackgroundSymbolRescanRemoteGuard:
    async def test_rescan_returns_early_for_remote_project(self, tmp_path, caplog):
        remote_dir = tmp_path / "remote-proj"
        remote_dir.mkdir()
        (remote_dir / "main.py").write_text("print('remote')")

        adapter = _StubGraphAdapter(_remote_names={"remote-proj"})
        ops = StructureOpsMixin()
        ops.built = SimpleNamespace(graph_adapter=adapter)

        with patch("menhir.infrastructure.project_scanner.ProjectScanner") as MockScanner:
            with caplog.at_level(logging.WARNING):
                result = await ops._background_symbol_rescan(
                    str(remote_dir), "remote-proj", "sess", "user", tier="operator"
                )

        assert result is None
        MockScanner.assert_not_called()
        assert adapter._write_calls == []
        assert "remote-proj" in caplog.text
        assert "remote" in caplog.text


class TestIngestRemoteGuards:
    async def test_ingest_document_refuses_remote_project(self, tmp_path):
        doc_dir = tmp_path / "remote-proj"
        doc_dir.mkdir()
        doc = doc_dir / "doc.txt"
        doc.write_text("hello")

        adapter = _StubGraphAdapter(_remote_names={"remote-proj"})
        ops = IngestScanMixin()
        ops.built = SimpleNamespace(graph_adapter=adapter)

        with pytest.raises(ProjectIdentityRefused) as excinfo:
            await ops.ingest_document(
                str(doc), project="remote-proj", session_id="sess", user_id="user"
            )

        assert str(excinfo.value) == (
            "Project remote-proj is a remote checkout; it is updated only by "
            "observation upload (menhir sync --send-observation)."
        )

    async def test_scan_and_write_project_refuses_remote_project(self, tmp_path):
        proj_dir = tmp_path / "remote-proj"
        proj_dir.mkdir()
        (proj_dir / "main.py").write_text("print('remote')")

        adapter = _StubGraphAdapter(_remote_names={"remote-proj"})
        ops = IngestScanMixin()
        ops.built = SimpleNamespace(graph_adapter=adapter)

        with pytest.raises(ProjectIdentityRefused) as excinfo:
            await ops.scan_and_write_project(
                str(proj_dir), name="remote-proj", force=False,
                session_id="sess", user_id="user",
            )

        assert str(excinfo.value) == (
            "Project remote-proj is a remote checkout; it is updated only by "
            "observation upload (menhir sync --send-observation)."
        )
        assert adapter._write_calls == []

    async def test_write_project_structure_refuses_remote_project(self):
        adapter = _StubGraphAdapter(_remote_names={"remote-proj"})
        ops = StructureOpsMixin()
        ops.built = SimpleNamespace(graph_adapter=adapter)

        with pytest.raises(ProjectIdentityRefused) as excinfo:
            await ops.write_project_structure(
                {"name": "remote-proj"}, session_id="sess", user_id="user"
            )

        assert str(excinfo.value) == (
            "Project remote-proj is a remote checkout; it is updated only by "
            "observation upload (menhir sync --send-observation)."
        )
        assert adapter._write_calls == []
