from __future__ import annotations

from pathlib import Path

import pytest


@pytest.mark.unit
def test_tmp_path_is_scoped_to_repository_test_storage(tmp_path: Path) -> None:
    repository_root = Path(__file__).resolve().parents[1]
    expected_root = (repository_root / ".agent" / "test_tmp" / "pytest_tmp").resolve()

    assert tmp_path.resolve().is_relative_to(expected_root)
