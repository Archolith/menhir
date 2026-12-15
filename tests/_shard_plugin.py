"""CI sharding hook: keep only this shard's files when MENHIR_TEST_SHARD is set.

Called from tests/conftest.py's trylast ``pytest_collection_modifyitems`` (``pytest_plugins`` is
not allowed in a non-root conftest). Runs after
``-m`` deselection; whole files go to one shard so ``--dist loadfile`` and file-scoped
fixtures hold, and xdist workers recompute identically from the same collected items.
"""

from __future__ import annotations

import os

import pytest

from tests._test_shard import parse_shard, select_shard_files


def apply_shard(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = parse_shard(os.environ.get("MENHIR_TEST_SHARD"))
    if shard is None:
        return
    index, total = shard

    file_item_counts: dict[str, int] = {}
    for item in items:
        file_part = item.nodeid.split("::", 1)[0]
        file_item_counts[file_part] = file_item_counts.get(file_part, 0) + 1

    shard_files = select_shard_files(file_item_counts, index, total)
    kept = [item for item in items if item.nodeid.split("::", 1)[0] in shard_files]
    dropped = [item for item in items if item.nodeid.split("::", 1)[0] not in shard_files]

    items[:] = kept
    if dropped:
        config.hook.pytest_deselected(items=dropped)
