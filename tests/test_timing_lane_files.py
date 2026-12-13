"""The `timing` lane collects only the files in tests/timing_files.txt (CI passes them to pytest).

This guard fails when a `timing`-marked test lives outside that list, so the lane cannot silently
lose a test, and when a listed file no longer carries the marker or does not exist.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"
LIST_FILE = TESTS / "timing_files.txt"


def _listed() -> set[str]:
    lines = LIST_FILE.read_text(encoding="utf-8").splitlines()
    # No comments: CI passes the file's contents to pytest as arguments (`$(cat ...)`).
    return {line.strip() for line in lines if line.strip()}


def _is_timing_mark(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "timing" and (
        isinstance(node.value, ast.Attribute) and node.value.attr == "mark"
    )


def _timing_files() -> set[str]:
    found: set[str] = set()
    for path in sorted(TESTS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(_is_timing_mark(node) for node in ast.walk(tree)):
            found.add(path.relative_to(REPO).as_posix())
    return found


def test_every_timing_marked_file_is_in_the_timing_lane_list() -> None:
    missing = _timing_files() - _listed()
    assert not missing, (
        f"timing-marked tests outside tests/timing_files.txt: {sorted(missing)}; add the file, "
        "or the CI timing lane will not run them"
    )


def test_every_listed_timing_file_exists_and_is_marked() -> None:
    listed = _listed()
    assert listed, "tests/timing_files.txt is empty"
    stale = {p for p in listed if not (REPO / p).is_file()}
    assert not stale, f"listed timing files that do not exist: {sorted(stale)}"
    unmarked = listed - _timing_files()
    assert not unmarked, f"listed files with no `pytest.mark.timing`: {sorted(unmarked)}"
