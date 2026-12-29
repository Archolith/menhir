"""CI sharding hook: keep only this shard's files when MENHIR_TEST_SHARD is set.

Called from tests/conftest.py's trylast ``pytest_collection_modifyitems`` (``pytest_plugins`` is
not allowed in a non-root conftest). Runs after
``-m`` deselection; whole files go to one shard so ``--dist loadfile`` and file-scoped
fixtures hold, and xdist workers recompute identically from the same collected items.

Files are balanced by test count, or by estimated seconds when MENHIR_TEST_SHARD_SECONDS names a
timing table (the online job: tests/online_test_seconds.json, see scripts/online_test_seconds.py).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests._test_shard import parse_shard, select_shard_files, weigh_files

_REPO_ROOT = Path(__file__).resolve().parents[1]


def apply_shard(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = parse_shard(os.environ.get("MENHIR_TEST_SHARD"))
    if shard is None:
        return
    index, total = shard

    file_item_counts: dict[str, int] = {}
    for item in items:
        file_part = item.nodeid.split("::", 1)[0]
        file_item_counts[file_part] = file_item_counts.get(file_part, 0) + 1

    weights: dict[str, float] = dict(file_item_counts)
    table = os.environ.get("MENHIR_TEST_SHARD_SECONDS")
    if table:
        weights = weigh_files(file_item_counts, json.loads((_REPO_ROOT / table).read_text(encoding="utf-8")))
    shard_files = select_shard_files(weights, index, total)
    kept = [item for item in items if item.nodeid.split("::", 1)[0] in shard_files]
    dropped = [item for item in items if item.nodeid.split("::", 1)[0] not in shard_files]

    items[:] = kept
    if dropped:
        config.hook.pytest_deselected(items=dropped)
