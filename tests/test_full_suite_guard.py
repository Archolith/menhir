"""The local full-suite guard: stops a whole-suite run, lets focused runs and CI through."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._full_suite_guard import BYPASS, is_full_local_run


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("", encoding="utf-8")
    return tmp_path


def _full(root: Path, args: list[str], env: dict[str, str] | None = None, keyword: str = "",
          cwd: Path | None = None) -> bool:
    return is_full_local_run(args, rootdir=root, invocation_dir=cwd or root, env=env or {}, keyword=keyword)


@pytest.mark.parametrize("args", [[], ["tests"], ["tests/"], ["."]])
def test_whole_suite_locally_is_stopped(root: Path, args: list[str]) -> None:
    assert _full(root, args) is True


def test_whole_suite_from_inside_tests_dir_is_stopped(root: Path) -> None:
    assert _full(root, ["."], cwd=root / "tests") is True


@pytest.mark.parametrize("args", [["tests/test_x.py"], ["tests/test_x.py::test_a"], ["tests", "tests/test_x.py"]])
def test_focused_runs_pass(root: Path, args: list[str]) -> None:
    assert _full(root, args) is False


def test_keyword_selection_passes(root: Path) -> None:
    assert _full(root, [], keyword="ledger") is False


@pytest.mark.parametrize("env", [{"CI": "true"}, {"GITHUB_ACTIONS": "true"}, {BYPASS: "1"},
                                 {"PYTEST_XDIST_WORKER": "gw0"}])
def test_ci_workers_and_bypass_pass(root: Path, env: dict[str, str]) -> None:
    assert _full(root, [], env=env) is False


def test_falsy_values_do_not_bypass(root: Path) -> None:
    assert _full(root, [], env={"CI": "false", BYPASS: "0"}) is True
