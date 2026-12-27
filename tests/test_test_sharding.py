"""Tests for the CI test sharding hook (MENHIR_TEST_SHARD).

Offline only: unit tests for the pure helpers plus a collect-only integration test over
three small files. Explicit file args keep the subprocess runs clear of the full-suite
guard in tests/_full_suite_guard.py (a run naming no file/node/-k is "full").
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._test_shard import parse_shard, select_shard_files

REPO_ROOT = Path(__file__).resolve().parents[1]

COLLECT_FILES = [
    "tests/test_ci_pr_scope.py",
    "tests/test_bump.py",
    "tests/test_forgejo_workflows.py",
]


# --- parse_shard -----------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("1/1", (1, 1)),
        ("1/2", (1, 2)),
        ("2/2", (2, 2)),
        ("3/5", (3, 5)),
        (" 1/2 ", (1, 2)),
    ],
)
def test_parse_shard_valid(value: str | None, expected: tuple[int, int] | None) -> None:
    assert parse_shard(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "0/2",
        "3/2",
        "2/1",
        "1/0",
        "0/0",
        "-1/2",
        "1/-2",
        "a/b",
        "1/b",
        "a/2",
        "1.5/2",
        "1",
        "1/",
        "/2",
        "/",
        "1/2/3",
        "1//2",
        "1-2",
    ],
)
def test_parse_shard_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        parse_shard(value)


# --- select_shard_files ----------------------------------------------------


def test_select_shard_files_single_shard_gets_everything() -> None:
    counts = {"a.py": 3, "b.py": 1, "c.py": 2}
    assert select_shard_files(counts, 1, 1) == {"a.py", "b.py", "c.py"}


def test_select_shard_files_empty() -> None:
    assert select_shard_files({}, 1, 2) == set()
    assert select_shard_files({}, 2, 2) == set()


def test_select_shard_files_greedy_balance() -> None:
    # Sorted by (-count, path): a10 -> shard1, b9 -> shard2, c8 -> shard2 (9 < 10),
    # d1 -> shard1 (10 < 17), e1 -> shard1 (11 < 17).
    counts = {"a.py": 10, "b.py": 9, "c.py": 8, "d.py": 1, "e.py": 1}
    assert select_shard_files(counts, 1, 2) == {"a.py", "d.py", "e.py"}
    assert select_shard_files(counts, 2, 2) == {"b.py", "c.py"}


def test_select_shard_files_tie_breaks_to_lowest_shard() -> None:
    # Equal counts sort by path; the third file ties on load and goes to shard 1.
    counts = {"b.py": 5, "a.py": 5, "c.py": 5}
    assert select_shard_files(counts, 1, 2) == {"a.py", "c.py"}
    assert select_shard_files(counts, 2, 2) == {"b.py"}


@pytest.mark.parametrize("total", [1, 2, 3, 4, 7])
def test_select_shard_files_union_and_disjoint(total: int) -> None:
    counts = {f"tests/test_{name}.py": count for name, count in [
        ("a", 10), ("b", 1), ("c", 7), ("d", 7), ("e", 3), ("f", 0),
    ]}
    shards = [select_shard_files(counts, index, total) for index in range(1, total + 1)]
    union: set[str] = set()
    for shard in shards:
        assert union.isdisjoint(shard)
        union |= shard
    assert union == set(counts)


def test_select_shard_files_more_shards_than_files() -> None:
    counts = {"a.py": 2, "b.py": 1}
    shards = [select_shard_files(counts, index, 4) for index in range(1, 5)]
    assert shards[0] == {"a.py"}
    assert shards[1] == {"b.py"}
    assert shards[2] == set()
    assert shards[3] == set()


def test_select_shard_files_deterministic_regardless_of_dict_order() -> None:
    counts = {"a.py": 10, "b.py": 9, "c.py": 8, "d.py": 1, "e.py": 1, "f.py": 5}
    reversed_counts = dict(reversed(list(counts.items())))
    for index in (1, 2, 3):
        first = select_shard_files(counts, index, 3)
        assert first == select_shard_files(counts, index, 3)
        assert first == select_shard_files(reversed_counts, index, 3)


@pytest.mark.parametrize("index,total", [(0, 2), (3, 2), (1, 0), (0, 0), (-1, 2), (1, -1)])
def test_select_shard_files_invalid_index_or_total(index: int, total: int) -> None:
    with pytest.raises(ValueError):
        select_shard_files({"a.py": 1}, index, total)


# --- integration: collect-only through the plugin --------------------------


def _collect_nodeids(shard: str | None) -> set[str]:
    env = os.environ.copy()
    env.pop("MENHIR_TEST_SELECTION", None)  # a partial CI run may not list COLLECT_FILES
    if shard is None:
        env.pop("MENHIR_TEST_SHARD", None)
    else:
        env["MENHIR_TEST_SHARD"] = shard
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            *COLLECT_FILES,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, (
        f"collect-only failed for MENHIR_TEST_SHARD={shard!r}:\n{result.stdout}\n{result.stderr}"
    )
    nodeids = {
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip().startswith("tests/") and "::" in line
    }
    assert nodeids, f"no nodeids collected for MENHIR_TEST_SHARD={shard!r}:\n{result.stdout}"
    return nodeids


def test_sharding_partitions_collected_items_by_file() -> None:
    unsharded = _collect_nodeids(None)
    shard1 = _collect_nodeids("1/2")
    shard2 = _collect_nodeids("2/2")

    assert shard1, "shard 1/2 collected nothing"
    assert shard2, "shard 2/2 collected nothing"
    assert shard1.isdisjoint(shard2)
    assert shard1 | shard2 == unsharded

    # No file is split across shards.
    files1 = {nodeid.split("::", 1)[0] for nodeid in shard1}
    files2 = {nodeid.split("::", 1)[0] for nodeid in shard2}
    assert files1.isdisjoint(files2)
    for file_part in files1 | files2:
        file_items = {n for n in unsharded if n.split("::", 1)[0] == file_part}
        assert file_items <= shard1 or file_items <= shard2
