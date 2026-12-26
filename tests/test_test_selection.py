"""The CI selection hook (MENHIR_TEST_SELECTION) collects the listed test files and no others."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._selection_plugin import SELECTION_ENV, allow_empty_selection, is_left_out

REPO = Path(__file__).resolve().parents[1]
LISTED = "tests/test_forgejo_workflows.py"


@pytest.fixture
def selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "selected.txt"
    path.write_text(f"{LISTED}\n", encoding="utf-8")
    monkeypatch.setenv(SELECTION_ENV, str(path))
    return path


def test_only_unlisted_python_files_are_left_out(selection: Path) -> None:
    assert not is_left_out(REPO / LISTED)
    assert is_left_out(REPO / "tests/test_bump.py")
    assert not is_left_out(REPO / "tests/infrastructure")


@pytest.mark.parametrize("value", [None, ""])
def test_no_selection_leaves_nothing_out(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(SELECTION_ENV, raising=False)
    else:
        monkeypatch.setenv(SELECTION_ENV, value)
    assert not is_left_out(REPO / "tests/test_bump.py")
    assert _status_after(pytest.ExitCode.NO_TESTS_COLLECTED) == pytest.ExitCode.NO_TESTS_COLLECTED


def test_a_missing_list_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(SELECTION_ENV, str(tmp_path / "missing.txt"))
    with pytest.raises(FileNotFoundError):
        is_left_out(REPO / "tests/test_bump.py")


def _status_after(status: pytest.ExitCode) -> int:
    session = SimpleNamespace(exitstatus=status)
    allow_empty_selection(session)  # type: ignore[arg-type]
    return session.exitstatus


def test_a_selected_run_may_be_empty_but_not_red(selection: Path) -> None:
    assert _status_after(pytest.ExitCode.NO_TESTS_COLLECTED) == pytest.ExitCode.OK
    assert _status_after(pytest.ExitCode.TESTS_FAILED) == pytest.ExitCode.TESTS_FAILED


@pytest.mark.parametrize(("marker", "code"), [("not online", 0), ("online", 0)])
def test_pytest_collects_only_the_listed_files(selection: Path, marker: str, code: int) -> None:
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", marker, "tests"]
    # A sharded job's own shard would drop the one listed file from every shard but the first.
    env = {**{k: v for k, v in os.environ.items() if k != "MENHIR_TEST_SHARD"}, "CI": "1"}
    done = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, timeout=50)
    assert done.returncode == code, done.stdout + done.stderr
    collected = {line.split("::")[0] for line in done.stdout.splitlines() if "::" in line}
    assert collected == ({LISTED} if marker == "not online" else set())
