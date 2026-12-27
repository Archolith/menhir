"""CI selection hook: collect only the test files listed in the file MENHIR_TEST_SELECTION names.

.github/scripts/pr_scope.sh writes that list for a pull request push. The files are not passed to
pytest as arguments because pytest scans a whole folder again for each one: 700 files took 72
seconds to collect that way and 1.3 seconds this way. tests/conftest.py calls these from its hooks.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

import pytest

SELECTION_ENV = "MENHIR_TEST_SELECTION"
_REPO = Path(__file__).resolve().parents[1]


@functools.cache
def _selected(list_file: str) -> frozenset[Path]:
    lines = Path(list_file).read_text(encoding="utf-8").splitlines()
    return frozenset(_REPO / line for line in lines if line)


def is_left_out(path: Path) -> bool:
    """True for a test file that a selection is set for and does not name."""
    list_file = os.environ.get(SELECTION_ENV)
    return bool(list_file) and path.suffix == ".py" and path not in _selected(list_file)


def allow_empty_selection(session: pytest.Session) -> None:
    """Let a selected run pass with no test, as when no picked file falls to this shard.

    A run of everything still fails on it.
    """
    if os.environ.get(SELECTION_ENV) and session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.exitstatus = pytest.ExitCode.OK
