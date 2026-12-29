"""Rebuild tests/online_test_seconds.json, the timings CI uses to balance the online shards.

Save the log of every ``online-shard`` job of one green full run (a merge-queue run, since a PR push
runs only the affected tests), then name them all:

    gh api repos/Archolith/menhir/actions/jobs/<job id>/logs > shard-1.log
    python scripts/online_test_seconds.py shard-1.log shard-2.log ...

A test's time is the gap to the previous result of the same xdist worker, so it includes fixtures.
Files under ``LISTED_FROM_SECONDS`` are left out: they share the ``default`` seconds per test.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

TABLE = Path(__file__).resolve().parents[1] / "tests" / "online_test_seconds.json"
LISTED_FROM_SECONDS = 10.0
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_RESULT = re.compile(r"^(\S+)Z \[(gw\d+)\] \[ *\d+%\] [A-Z]+ ([^\s:]+)::")


def read_log(lines: Iterable[str], seconds: Counter[str], tests: Counter[str]) -> None:
    """Add one shard log's seconds and result counts per test file."""
    last: dict[str, datetime] = {}
    first: datetime | None = None
    for line in lines:
        match = _RESULT.match(_ANSI.sub("", line.lstrip("﻿")))
        if match is None:
            continue
        stamp, worker, path = match.groups()
        now = datetime.fromisoformat(stamp[:26])
        first = first or now
        seconds[path] += (now - last.get(worker, first)).total_seconds()
        tests[path] += 1
        last[worker] = now


def build_table(seconds: Counter[str], tests: Counter[str]) -> dict[str, Any]:
    """Seconds per test: one rate per slow file and a shared one for the rest."""
    slow = sorted(path for path in tests if seconds[path] >= LISTED_FROM_SECONDS)
    rest = [path for path in tests if seconds[path] < LISTED_FROM_SECONDS]
    rest_tests = sum(tests[path] for path in rest)
    default = sum(seconds[path] for path in rest) / rest_tests if rest_tests else 1.0
    return {
        "default": round(default, 2),
        "files": {path: round(seconds[path] / tests[path], 2) for path in slow},
    }


def main(logs: list[str]) -> int:
    if not logs:
        print(__doc__)
        return 2
    seconds: Counter[str] = Counter()
    tests: Counter[str] = Counter()
    for log in logs:
        before = sum(tests.values())
        with open(log, encoding="utf-8", errors="replace") as lines:
            read_log(lines, seconds, tests)
        if sum(tests.values()) == before:
            print(f"{log}: no test results found; nothing written")
            return 1
    table = build_table(seconds, tests)
    TABLE.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{TABLE.name}: {len(table['files'])} slow files of {len(tests)}, {sum(tests.values())} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
