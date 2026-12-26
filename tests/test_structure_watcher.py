"""Tests for the structure watcher scheduler job."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend

from menhir.services.maintenance_scheduler import MaintenanceScheduler


# ---------------------------------------------------------------------------
# Minimal stubs for SchedulerGraphAdapter (structure watcher subset)
# ---------------------------------------------------------------------------


def _legacy_identity_file(root, project_id: str) -> None:
    """A `.agent/project-id` as earlier Menhir versions left it; Menhir now only reads these."""
    import json

    path = Path(root) / ".agent" / "project-id"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "project_id": project_id}), encoding="utf-8")


@dataclass
class _StubGraphAdapter:
    """Minimal graph adapter stub for structure watcher tests."""
    _projects: list[dict[str, str]] = field(default_factory=list)
    active_writers: list[dict[str, object]] = field(default_factory=list)
    _fingerprints: dict[str, str] = field(default_factory=dict)
    _write_calls: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def backend(self):
        return build_graph_backend(self.neo4j)

    @property
    def neo4j(self):
        """CF-257. The watcher now settles identity before writing, so it needs a graph handle.

        Returns a binding for whatever root it is asked about, which models the state after the
        phase 2b backfill. Tests that reach the write path also publish the matching per-checkout
        identity file: the watcher may continue that established claim, but a host/path binding
        alone is no longer authority to adopt it.
        """
        projects = self._projects

        class _Neo4j:
            @staticmethod
            def execute(cypher, params=None):
                if "MATCH (p:ProjectIdentity)" in cypher and "RETURN p.project_id AS id, " in cypher:
                    # `p.project_id <> $project_id` is part of this statement and MUST be honoured:
                    # the same read backs both `binding_for_root` (no exclusion) and the rival
                    # scan (excludes the id being bound). A stub that ignored it reported the
                    # project as its own rival, and every watcher re-scan was refused as contested.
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
        return set()

    def list_structure_projects(self) -> list[dict[str, str]]:
        return self._projects

    def get_scan_fingerprint(
        self, project_name: str, *, project_id: str | None = None
    ) -> str | None:
        return self._fingerprints.get(project_name)

    def describe_active_writers(self, project_id: str) -> list[dict[str, object]]:
        return self.active_writers

    def get_scan_folders(self, project_id: str) -> dict[str, list[str]]:
        return {}

    def begin_structure_scan(self, claim: object) -> int:
        return 1

    def refresh_indexed_binding(self, *args: object, **kwargs: object) -> bool:
        return False

    def write_project_structure(self, scan: object, session_id: str, user_id: str, **_: object) -> dict[str, int]:
        self._write_calls.append((getattr(scan, "name", ""), session_id, user_id))
        return {"entities": 5, "edges": 3}

    # Required by SchedulerGraphAdapter protocol but unused by watcher
    def fetch_memory_overview(self, namespace=None) -> dict[str, object]:
        return {}

    def fetch_failed_episode_retry_candidates(self, limit: int = 100) -> list[dict[str, object]]:
        return []

    def linked_twin_artifact(self, episode_uuid: str) -> None:
        return None

    def stamp_ingest_metadata(self, **kwargs: object) -> object:
        return None

    def mark_episode_ready(self, *args: object, **kwargs: object) -> bool:
        return False


@dataclass
class _StubIngestService:
    """Minimal ingest service stub."""
    async def recover_stale_enrichment_leases(self, limit: int = 100) -> tuple[int, int]:
        return (0, 0)

    async def requeue_failed_episode(self, episode_uuid: str) -> bool:
        return False

    def get_queue_depth(self) -> int:
        return 0

    def get_failed_enrichment_count(self) -> int:
        return 0

    def get_max_enrichment_attempts(self) -> int:
        return 3

    def get_context_window_retry_attempts(self) -> int:
        return 6


@dataclass
class _FakeScan:
    name: str = "test-project"
    scan_fingerprint: str = "new-fp-abc"


# ---------------------------------------------------------------------------
# Tests: refresh_structure_graphs task function
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _redirect_project_index(tmp_path):
    """Prevent tests from overwriting the real project-index.json."""
    fake_path = tmp_path / "project-index.json"
    with patch("menhir.services.scheduler_tasks_telemetry._PROJECT_INDEX_PATH", fake_path):
        yield fake_path


class TestRefreshStructureGraphs:
    """Tests for the refresh_structure_graphs scheduler task."""

    async def test_no_known_projects_returns_zeros(self):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        adapter = _StubGraphAdapter(_projects=[])
        result = await refresh_structure_graphs(adapter)

        assert result["projects_known"] == 0
        assert result["scanned"] == 0
        assert result["skipped"] == 0
        assert result["errors"] == 0

    async def test_unchanged_fingerprint_skips(self, tmp_path):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "my-proj"
        project_dir.mkdir()
        (project_dir / "main.py").write_text("print('hello')")

        adapter = _StubGraphAdapter(
            _projects=[{"name": "my-proj", "root_path": str(project_dir)}],
            _fingerprints={"my-proj": "will-match"},
        )

        fake_scan = _FakeScan(name="my-proj", scan_fingerprint="will-match")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        assert result["projects_known"] == 1
        assert result["skipped"] == 1
        assert result["scanned"] == 0
        assert len(adapter._write_calls) == 0

    @pytest.mark.parametrize(("age_s", "skipped"), [(5, 1), (901, 0)])
    async def test_a_project_being_saved_is_left_alone(self, tmp_path, age_s, skipped):
        """A new scan number would stop the save. A slot past 15 minutes belongs to a dead writer."""
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        _legacy_identity_file(tmp_path, "id-my-proj")
        adapter = _StubGraphAdapter(
            _projects=[{"name": "my-proj", "root_path": str(tmp_path)}],
            active_writers=[{"id": "w", "age_s": age_s}],
        )
        with (
            patch("menhir.infrastructure.project_scanner.ProjectScanner") as scanner,
            patch.object(adapter, "begin_structure_scan", return_value=1) as begin,
        ):
            scanner.return_value.scan.return_value = _FakeScan(name="my-proj")
            result = await refresh_structure_graphs(adapter)

        assert (result["skipped"], result["scanned"]) == (skipped, 1 - skipped)
        assert begin.called is not bool(skipped)
        assert result["details"][0]["status"] == ("save_in_progress" if skipped else "refreshed")

    async def test_changed_fingerprint_rescans(self, tmp_path):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "my-proj"
        project_dir.mkdir()
        (project_dir / "main.py").write_text("print('hello')")
        _legacy_identity_file(project_dir, "id-my-proj")

        adapter = _StubGraphAdapter(
            _projects=[{"name": "my-proj", "root_path": str(project_dir)}],
            _fingerprints={"my-proj": "old-fp"},
        )

        fake_scan = _FakeScan(name="my-proj", scan_fingerprint="new-fp")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        assert result["projects_known"] == 1
        assert result["scanned"] == 1
        assert result["skipped"] == 0
        assert len(adapter._write_calls) == 1
        assert adapter._write_calls[0] == ("my-proj", "watcher", "system")

    async def test_a_rescan_keeps_the_chosen_function_folders(self, tmp_path):
        """Without them the watcher would replace the functions someone asked for."""
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        _legacy_identity_file(tmp_path, "id-my-proj")
        adapter = _StubGraphAdapter(_projects=[{"name": "my-proj", "root_path": str(tmp_path)}])
        with (
            patch("menhir.infrastructure.project_scanner.ProjectScanner") as scanner,
            patch.object(adapter, "get_scan_folders", return_value={"function_folders": ["kernel"]}) as stored,
        ):
            scanner.return_value.scan.return_value = _FakeScan(name="my-proj")
            result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1
        stored.assert_called_once_with("id-my-proj")
        assert scanner.return_value.scan.call_args.kwargs["function_folders"] == ["kernel"]

    async def test_a_rescan_reads_only_changed_files(self, tmp_path, monkeypatch):
        """Every round scans every project whole, so an unchanged file must cost no parse."""
        from menhir.infrastructure import project_scanner_imports, scan_memory
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(scan_memory, "_SETTLED_SECONDS", -1.0)
        project_dir = tmp_path / "my-proj"
        project_dir.mkdir()
        for name in ("one", "two"):
            (project_dir / f"{name}.py").write_text(f"def {name}(): ...\n")
        _legacy_identity_file(project_dir, "id-my-proj")
        adapter = _StubGraphAdapter(
            _projects=[{"name": "my-proj", "root_path": str(project_dir)}],
            _fingerprints={"my-proj": "old-fp"},
        )
        parsed = []
        parse = project_scanner_imports._parse_python
        monkeypatch.setattr(
            project_scanner_imports, "_parse_python", lambda text: parsed.append(text) or parse(text)
        )

        await refresh_structure_graphs(adapter)
        assert len(parsed) == 2
        (project_dir / "two.py").write_text("def other(): ...\n")
        result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1 and result["errors"] == 0
        assert parsed[2:] == ["def other(): ...\n"]

    async def test_missing_path_counts_as_error(self):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        adapter = _StubGraphAdapter(
            _projects=[{"name": "gone", "root_path": "/nonexistent/path/xyz"}],
        )
        result = await refresh_structure_graphs(adapter)

        assert result["projects_known"] == 1
        assert result["errors"] == 1
        assert result["scanned"] == 0
        assert result["details"][0]["status"] == "path_missing"

    async def test_other_host_project_is_skipped_without_touching_disk(
        self, tmp_path, monkeypatch
    ):
        from menhir.services import scheduler_tasks_structure
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "other-proj"
        project_dir.mkdir()
        monkeypatch.setattr(scheduler_tasks_structure, "binding_host", lambda: "workstation")
        probed: list[str] = []
        monkeypatch.setattr(
            scheduler_tasks_structure.os.path,
            "isdir",
            lambda p: probed.append(str(p)) or False,
        )

        adapter = _StubGraphAdapter(
            _projects=[{
                "name": "other-proj",
                "root_path": str(project_dir),
                "bound_host": "laptop",
            }],
        )
        result = await refresh_structure_graphs(adapter)

        assert result["projects_known"] == 1
        assert result["skipped"] == 1
        assert result["errors"] == 0
        assert result["scanned"] == 0
        assert result["details"] == [
            {"project": "other-proj", "status": "other_host", "host": "laptop"}
        ]
        assert probed == []
        assert len(adapter._write_calls) == 0

    async def test_same_host_in_another_case_is_still_processed(self, tmp_path, monkeypatch):
        from menhir.services import scheduler_tasks_structure
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "my-proj"
        project_dir.mkdir()
        (project_dir / "main.py").write_text("print('hello')")
        _legacy_identity_file(project_dir, "id-my-proj")
        monkeypatch.setattr(scheduler_tasks_structure, "binding_host", lambda: "workstation")

        adapter = _StubGraphAdapter(
            _projects=[{
                "name": "my-proj",
                "root_path": str(project_dir),
                "bound_host": "WorkStation",
            }],
            _fingerprints={"my-proj": "old-fp"},
        )

        fake_scan = _FakeScan(name="my-proj", scan_fingerprint="new-fp")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1
        assert result["skipped"] == 0
        assert result["errors"] == 0
        assert len(adapter._write_calls) == 1

    async def test_no_bound_host_behaves_as_before(self, tmp_path, monkeypatch):
        from menhir.services import scheduler_tasks_structure
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "my-proj"
        project_dir.mkdir()
        (project_dir / "main.py").write_text("print('hello')")
        _legacy_identity_file(project_dir, "id-my-proj")
        monkeypatch.setattr(scheduler_tasks_structure, "binding_host", lambda: "workstation")

        adapter = _StubGraphAdapter(
            _projects=[
                {"name": "my-proj", "root_path": str(project_dir)},
                {"name": "gone", "root_path": "/nonexistent/path/xyz", "bound_host": ""},
            ],
        )

        fake_scan = _FakeScan(name="my-proj", scan_fingerprint="new-fp")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1
        assert result["skipped"] == 0
        assert result["errors"] == 1
        assert result["details"][1] == {"project": "gone", "status": "path_missing"}

    async def test_scan_exception_counts_as_error(self, tmp_path):
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "bad-proj"
        project_dir.mkdir()
        _legacy_identity_file(project_dir, "id-bad-proj")

        adapter = _StubGraphAdapter(
            _projects=[{"name": "bad-proj", "root_path": str(project_dir)}],
        )

        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.side_effect = RuntimeError("scan boom")
            result = await refresh_structure_graphs(adapter)

        assert result["errors"] == 1
        assert result["scanned"] == 0
        assert "scan_error" in result["details"][0]["status"]

    async def test_stored_fingerprint_from_a_scan_with_an_unread_file_is_rescanned(
        self, tmp_path, monkeypatch
    ):
        """A stored scan with an unread file does not hide the next scan that can read it."""
        from menhir.infrastructure import project_scanner
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "my-proj"
        source = project_dir / "src" / "app.ts"
        source.parent.mkdir(parents=True)
        source.write_text("export function hello(): number { return 1 }\n")
        _legacy_identity_file(project_dir, "id-my-proj")
        real_read = project_scanner._read_text_for_scan

        def unreadable(path):
            if Path(path) == source:
                raise OSError("unreadable")
            return real_read(path)

        with monkeypatch.context() as patch:
            patch.setattr(project_scanner, "_read_text_for_scan", unreadable)
            stored = project_scanner.ProjectScanner().scan(project_dir, "my-proj").scan_fingerprint

        adapter = _StubGraphAdapter(
            _projects=[{"name": "my-proj", "root_path": str(project_dir)}],
            _fingerprints={"my-proj": stored},
        )
        result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1
        assert result["skipped"] == 0
        assert len(adapter._write_calls) == 1

    async def test_first_ingest_no_stored_fingerprint(self, tmp_path):
        """When no fingerprint is stored (first scan), project should be scanned."""
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        project_dir = tmp_path / "new-proj"
        project_dir.mkdir()
        (project_dir / "app.py").write_text("pass")
        _legacy_identity_file(project_dir, "id-new-proj")

        adapter = _StubGraphAdapter(
            _projects=[{"name": "new-proj", "root_path": str(project_dir)}],
            _fingerprints={},  # no stored fingerprint
        )

        fake_scan = _FakeScan(name="new-proj", scan_fingerprint="fresh-fp")
        with patch(
            "menhir.infrastructure.project_scanner.ProjectScanner"
        ) as MockScanner:
            MockScanner.return_value.scan.return_value = fake_scan
            result = await refresh_structure_graphs(adapter)

        assert result["scanned"] == 1
        assert len(adapter._write_calls) == 1

    async def test_project_index_written_for_hooks(self, tmp_path, _redirect_project_index):
        """Watcher writes project-index.json for hook integration."""
        from menhir.services.scheduler_tasks import refresh_structure_graphs

        adapter = _StubGraphAdapter(
            _projects=[
                {"name": "proj-a", "root_path": "/path/to/a"},
                {"name": "proj-b", "root_path": "/path/to/b"},
                {"name": "no-path", "root_path": ""},  # should be excluded
            ],
        )
        await refresh_structure_graphs(adapter)

        index_path: Path = _redirect_project_index
        assert index_path.exists()
        index = json.loads(index_path.read_text("utf-8"))
        assert len(index) == 2
        assert index[0]["name"] == "proj-a"
        assert index[1]["root_path"] == "/path/to/b"


# ---------------------------------------------------------------------------
# Tests: MaintenanceScheduler registration
# ---------------------------------------------------------------------------

class TestSchedulerWatcherRegistration:
    """Tests for watcher job registration in MaintenanceScheduler."""

    def test_watcher_job_registered_when_enabled(self):
        scheduler = MaintenanceScheduler(
            ingest_service=_StubIngestService(),
            graph_adapter=_StubGraphAdapter(),
            structure_watcher_enabled=True,
            structure_watcher_interval_s=600.0,
        )
        assert "refresh_structure_graphs" in scheduler._jobs
        assert scheduler._jobs["refresh_structure_graphs"].interval_s == 600.0

    def test_watcher_job_not_registered_when_disabled(self):
        scheduler = MaintenanceScheduler(
            ingest_service=_StubIngestService(),
            graph_adapter=_StubGraphAdapter(),
            structure_watcher_enabled=False,
        )
        assert "refresh_structure_graphs" not in scheduler._jobs

    @pytest.mark.parametrize(("watcher", "fill", "registered"), [
        (True, True, True), (True, False, False), (False, True, False),
    ])
    def test_the_folder_fill_needs_the_watcher_and_its_own_switch(self, watcher, fill, registered):
        scheduler = MaintenanceScheduler(
            ingest_service=_StubIngestService(), graph_adapter=_StubGraphAdapter(),
            structure_watcher_enabled=watcher, structure_fill_enabled=fill,
        )
        assert ("fill_large_projects" in scheduler._jobs) is registered

    @pytest.mark.asyncio
    async def test_the_scheduler_runs_the_folder_fill(self):
        adapter = _StubGraphAdapter()
        adapter.list_projects_to_fill = lambda: []
        scheduler = MaintenanceScheduler(ingest_service=_StubIngestService(), graph_adapter=adapter)
        scheduler._jobs = {"fill_large_projects": scheduler._jobs["fill_large_projects"]}
        await scheduler._run_due_jobs()
        assert scheduler._jobs["fill_large_projects"].last_result == {"projects": 0, "filled": 0, "details": []}

    def test_watcher_default_interval_is_1800(self):
        scheduler = MaintenanceScheduler(
            ingest_service=_StubIngestService(),
            graph_adapter=_StubGraphAdapter(),
        )
        assert "refresh_structure_graphs" in scheduler._jobs
        assert scheduler._jobs["refresh_structure_graphs"].interval_s == 1800.0

    def test_status_snapshot_includes_watcher_job(self):
        scheduler = MaintenanceScheduler(
            ingest_service=_StubIngestService(),
            graph_adapter=_StubGraphAdapter(),
            structure_watcher_enabled=True,
        )
        snapshot = scheduler.status_snapshot()
        assert "refresh_structure_graphs" in snapshot["jobs"]
