"""Tests for the CI test sharding hook (MENHIR_TEST_SHARD).

Offline only: unit tests for the pure helpers plus a collect-only integration test over
three small files. Explicit file args keep the subprocess runs clear of the full-suite
guard in tests/_full_suite_guard.py (a run naming no file/node/-k is "full").
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tests._test_shard import parse_shard, select_shard_files, weigh_files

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


def _collect_nodeids(shard: str | None, seconds: str | None = None) -> set[str]:
    env = os.environ.copy()
    env.pop("MENHIR_TEST_SHARD_SECONDS", None)  # CI sets it; only a test that asks for it may use it
    if seconds is not None:
        env["MENHIR_TEST_SHARD_SECONDS"] = seconds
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


def test_sharding_by_seconds_partitions_collected_items() -> None:
    table = "tests/online_test_seconds.json"
    unsharded = _collect_nodeids(None)
    shard1 = _collect_nodeids("1/2", table)
    shard2 = _collect_nodeids("2/2", table)

    assert shard1.isdisjoint(shard2)
    assert shard1 | shard2 == unsharded
    files1 = {nodeid.split("::", 1)[0] for nodeid in shard1}
    files2 = {nodeid.split("::", 1)[0] for nodeid in shard2}
    assert files1.isdisjoint(files2)


# --- weigh_files and the committed timing table ----------------------------


def test_weigh_files_uses_the_rate_of_a_listed_file_and_the_default_for_the_rest() -> None:
    table = {"default": 0.5, "files": {"slow.py": 8.0}}
    assert weigh_files({"slow.py": 3, "quick.py": 4}, table) == {"slow.py": 24.0, "quick.py": 2.0}
    assert weigh_files({}, table) == {}


def test_a_slow_file_with_few_tests_is_balanced_by_seconds() -> None:
    counts = {"slow_a.py": 5, "slow_b.py": 5, "other.py": 10}
    slow = {"slow_a.py", "slow_b.py"}
    # By count both slow files share a shard.
    assert slow <= select_shard_files(counts, 2, 2)
    weights = weigh_files(counts, {"default": 0.1, "files": {"slow_a.py": 100.0, "slow_b.py": 100.0}})
    shard1 = select_shard_files(weights, 1, 2)
    shard2 = select_shard_files(weights, 2, 2)
    assert len(slow & shard1) == 1
    assert len(slow & shard2) == 1


def test_the_committed_seconds_table_is_well_formed() -> None:
    table = json.loads((REPO_ROOT / "tests" / "online_test_seconds.json").read_text(encoding="utf-8"))
    assert table["default"] > 0
    assert table["files"]
    assert all(isinstance(rate, (int, float)) and rate > 0 for rate in table["files"].values())
    assert "tests/test_namespace_erase_members_online.py" in table["files"]
    assert "tests/test_namespace_erase_new_nodes_online.py" in table["files"]


# --- scripts/online_test_seconds.py ----------------------------------------


def _load_seconds_script():
    spec = importlib.util.spec_from_file_location(
        "online_test_seconds", REPO_ROOT / "scripts" / "online_test_seconds.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LOG = [
    "2026-12-28T10:00:00.0000000Z [gw0] [  1%] PASSED tests/test_slow_online.py::test_a",
    "2026-12-28T10:00:00.5000000Z [gw1] [  2%] PASSED tests/test_quick_online.py::test_b",
    "2026-12-28T10:00:20.0000000Z [gw0] [  3%] PASSED tests/test_slow_online.py::test_c[x-1]",
    "2026-12-28T10:00:20.5000000Z not a result line",
    "\x1b[32m2026-12-28T10:00:21.0000000Z [gw1] [  4%] PASSED\x1b[0m tests/test_quick_online.py::test_d",
]


def test_read_log_adds_seconds_per_worker_and_counts_results() -> None:
    script = _load_seconds_script()
    seconds: Counter[str] = Counter()
    tests: Counter[str] = Counter()
    script.read_log(_LOG, seconds, tests)

    # Each worker is timed from its own previous result; a worker's first result from the log's start.
    assert tests == Counter({"tests/test_slow_online.py": 2, "tests/test_quick_online.py": 2})
    assert seconds["tests/test_slow_online.py"] == pytest.approx(20.0)
    assert seconds["tests/test_quick_online.py"] == pytest.approx(0.5 + 20.5)


def test_build_table_lists_only_slow_files_and_averages_the_rest() -> None:
    script = _load_seconds_script()
    seconds = Counter({"slow.py": 40.0, "quick.py": 1.0, "other.py": 3.0})
    tests = Counter({"slow.py": 4, "quick.py": 2, "other.py": 2})
    assert script.build_table(seconds, tests) == {"default": 1.0, "files": {"slow.py": 10.0}}
