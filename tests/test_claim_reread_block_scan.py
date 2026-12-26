"""Static guard: every candidate_approval reader filter also skips reread-blocked messages."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "menhir"

READER_FILTER = re.compile(r"origin, ''\) <> 'candidate_approval'")
REREAD_PREDICATE_NAMES = ("claim_reread_allowed_cypher", "claim_reread_blocked")
#: How many neighbouring source lines may carry the predicate beside a reader filter.
NEIGHBOUR_LINES = 3
#: 2 Neo4j templates, 2 Neo4j record queries, 3 FalkorDB sites, 1 FalkorDB loader.
MIN_OCCURRENCES = 7


def _reader_filter_occurrences() -> list[tuple[str, int, str]]:
    """Return ``(path, line number, nearby source)`` for every reader filter occurrence."""
    occurrences: list[tuple[str, int, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not READER_FILTER.search(line):
                continue
            start = max(index - NEIGHBOUR_LINES, 0)
            nearby = "\n".join(lines[start : index + NEIGHBOUR_LINES + 1])
            occurrences.append((path.relative_to(ROOT).as_posix(), index + 1, nearby))
    return occurrences


def test_every_reader_filter_carries_the_reread_predicate() -> None:
    occurrences = _reader_filter_occurrences()
    assert len(occurrences) >= MIN_OCCURRENCES, occurrences
    for location, line_no, nearby in occurrences:
        assert any(name in nearby for name in REREAD_PREDICATE_NAMES), (
            f"{location}:{line_no} excludes candidate_approval rows but not "
            "claim_reread_blocked ones"
        )
