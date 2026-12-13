"""Tests never write the operator's real ~/.claude/hooks/project-index.json.

Required because refresh_structure_graphs rewrites scheduler_tasks._PROJECT_INDEX_PATH, which is
fixed at import to the real hook index; test_beacon_provider's watcher test once replaced it with a
single temp "shop" entry. The autouse isolated_project_index fixture in conftest.py prevents that.
"""

from __future__ import annotations

from pathlib import Path

from menhir.services import scheduler_tasks_telemetry as scheduler_tasks


def test_project_index_path_points_into_the_test_tmp_dir(tmp_path: Path) -> None:
    assert scheduler_tasks._PROJECT_INDEX_PATH == tmp_path / "project-index.json"


def test_writer_refuses_the_real_index_path_under_pytest(tmp_path: Path, monkeypatch) -> None:
    """Even with the fixture bypassed, a pytest run never writes the real hook index."""
    real = tmp_path / "real-project-index.json"
    monkeypatch.setattr(scheduler_tasks, "_REAL_PROJECT_INDEX_PATH", real)
    monkeypatch.setattr(scheduler_tasks, "_PROJECT_INDEX_PATH", real)

    scheduler_tasks._write_project_index([{"name": "shop", "root_path": str(tmp_path / "shop")}])

    assert not real.exists()


def test_writer_still_writes_the_real_index_outside_pytest(tmp_path: Path, monkeypatch) -> None:
    real = tmp_path / "real-project-index.json"
    monkeypatch.setattr(scheduler_tasks, "_REAL_PROJECT_INDEX_PATH", real)
    monkeypatch.setattr(scheduler_tasks, "_PROJECT_INDEX_PATH", real)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    scheduler_tasks._write_project_index([{"name": "menhir", "root_path": "C:/src/menhir"}])

    assert '"menhir"' in real.read_text(encoding="utf-8")


def test_writer_writes_any_other_path_under_pytest(tmp_path: Path) -> None:
    other = tmp_path / "elsewhere.json"
    scheduler_tasks._write_project_index([{"name": "a", "root_path": "/a"}], index_path=other)
    assert other.exists()
