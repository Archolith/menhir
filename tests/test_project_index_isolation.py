"""Tests never write the operator's real ~/.claude/hooks/project-index.json.

Required because refresh_structure_graphs rewrites scheduler_tasks._PROJECT_INDEX_PATH, which is
fixed at import to the real hook index; test_beacon_provider's watcher test once replaced it with a
single temp "shop" entry. The autouse isolated_project_index fixture in conftest.py prevents that.
"""

from __future__ import annotations

from pathlib import Path

from menhir.services import scheduler_tasks


def test_project_index_path_points_into_the_test_tmp_dir(tmp_path: Path) -> None:
    assert scheduler_tasks._PROJECT_INDEX_PATH == tmp_path / "project-index.json"
