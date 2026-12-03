"""Golden-file convention for frozen View baselines (#727 A0).

`assert_matches_golden(name, payload)` compares `payload` (already normalized, JSON-able) with
`tests/fixtures/view_baselines/<name>.json`. With `MENHIR_UPDATE_VIEW_BASELINES=1` it rewrites the
file and then FAILS, so an update can never pass silently in CI. A missing golden fails the same way.
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Any

import pytest

GOLDEN_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "view_baselines"
UPDATE_ENV = "MENHIR_UPDATE_VIEW_BASELINES"
_REWRITTEN = "baseline rewritten; review the diff and rerun without the flag"


def dump(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def assert_matches_golden(name: str, payload: Any) -> None:
    path = GOLDEN_DIR / f"{name}.json"
    text = dump(payload)
    if os.environ.get(UPDATE_ENV) == "1":
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        pytest.fail(f"{_REWRITTEN}: {path.name}")
    if not path.exists():
        pytest.fail(f"missing golden {path.name}; generate with {UPDATE_ENV}=1; {_REWRITTEN}")
    expected = path.read_bytes().decode("utf-8")
    if expected != text:
        diff = "".join(difflib.unified_diff(
            expected.splitlines(keepends=True), text.splitlines(keepends=True),
            fromfile=f"golden/{path.name}", tofile="actual", n=3,
        ))
        pytest.fail(f"stored View output differs from golden {path.name}:\n{diff[:6000]}")


def assert_matches_goldens(payloads: dict[str, Any]) -> None:
    """Several goldens from one expensive setup: write all (update mode) or report all diffs, once."""
    problems: list[str] = []
    update = os.environ.get(UPDATE_ENV) == "1"
    for name, payload in payloads.items():
        try:
            assert_matches_golden(name, payload)
        except pytest.fail.Exception as exc:  # collected so one failure does not hide the others
            problems.append(str(exc))
    if problems:
        pytest.fail("\n".join(problems) if not update else
                    f"{_REWRITTEN}: " + ", ".join(f"{n}.json" for n in payloads))
