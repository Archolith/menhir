"""Pure helpers for splitting the test suite across CI shards.

Whole files go to one shard so ``--dist loadfile`` and file-scoped fixtures hold, and every
xdist worker recomputes the same assignment from the same collected items.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def parse_shard(value: str | None) -> tuple[int, int] | None:
    """Parse a ``"i/n"`` shard spec (1-based) or return None when unset/empty.

    Raises ValueError for anything malformed or out of range.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    parts = text.split("/")
    if len(parts) != 2:
        raise ValueError(f"invalid shard spec {value!r}: expected 'i/n'")
    try:
        index = int(parts[0].strip())
        total = int(parts[1].strip())
    except ValueError:
        raise ValueError(f"invalid shard spec {value!r}: expected 'i/n' with integer parts") from None
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"invalid shard spec {value!r}: expected 1 <= i <= n")
    return (index, total)


def weigh_files(file_item_counts: dict[str, int], table: Mapping[str, Any]) -> dict[str, float]:
    """Estimated seconds per file: its test count times its seconds per test in ``table``.

    A file the table does not list (new, or too quick to list) gets the ``default`` rate.
    """
    rates, default = table["files"], table["default"]
    return {path: count * rates.get(path, default) for path, count in file_item_counts.items()}


def select_shard_files(file_weights: Mapping[str, float], index: int, total: int) -> set[str]:
    """Return the files assigned to shard ``index`` (1-based) out of ``total`` shards.

    A weight is a test count or estimated seconds (``weigh_files``).
    Deterministic greedy balance: sort files by (-weight, path), assign each to the
    currently lightest shard, breaking ties toward the lowest shard number.
    """
    if total < 1:
        raise ValueError(f"invalid shard total {total}: expected >= 1")
    if not 1 <= index <= total:
        raise ValueError(f"invalid shard index {index}: expected 1 <= i <= {total}")

    shards: list[set[str]] = [set() for _ in range(total)]
    loads = [0.0] * total
    for path in sorted(file_weights, key=lambda p: (-file_weights[p], p)):
        target = min(range(total), key=lambda i: (loads[i], i))
        shards[target].add(path)
        loads[target] += file_weights[path]
    return set(shards[index - 1])
