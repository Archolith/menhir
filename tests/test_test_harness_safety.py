from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.mark.unit
def test_tmp_path_is_scoped_to_repository_test_storage(tmp_path: Path) -> None:
    repository_root = Path(__file__).resolve().parents[1]
    expected_root = Path(
        os.environ.get(
            "MENHIR_TEST_TMP_ROOT",
            str(Path.home() / ".codex" / "memories" / "pytest_tmp"),
        )
    ).resolve()
    expected_root /= repository_root.name

    assert tmp_path.resolve().is_relative_to(expected_root)
    assert tmp_path.parent.name.startswith("s-")
    assert not tmp_path.resolve().is_relative_to(repository_root)


@pytest.mark.unit
def test_powershell_runner_keeps_pytest_basetemp_absolute_on_windows() -> None:
    runner = (Path(__file__).resolve().parents[1] / "scripts" / "menhir.ps1").read_text(
        encoding="utf-8"
    )

    assert '(Join-Path $tmpRoot "pytest").Replace(\'\\\', \'/\')' in runner
    assert '$baseOpt = "--basetemp=$pytestBaseTmp"' in runner
