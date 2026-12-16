"""Structure reads are byte-stable: every sort that keys on a line or a route name has a tie-break.

Offline: a recording store captures the Cypher, so these pin the ORDER BY text. The online
counterparts (two ingests of one tree return identical symbols) need a live graph.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from menhir.infrastructure.graph_structure_reads import GraphStructureReads


class _Store:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls.append(" ".join(query.split()))
        return []


def test_context_sorts_same_line_symbols_by_name_then_path() -> None:
    store = _Store()
    GraphStructureReads(store).query_context("p", "a.py")
    assert "WITH sym ORDER BY sym.symbol_line, sym.name, sym.structure_path" in store.calls[0]


def test_endpoints_tie_break_on_structure_path() -> None:
    store = _Store()
    GraphStructureReads(store).query_endpoints("p")
    assert "ORDER BY n.name, n.structure_path" in store.calls[0]


def test_no_structure_read_sorts_symbols_by_line_alone() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "menhir" / "infrastructure"
    files = [
        root / "graph_structure_reads.py",
        root / "neo4j_backend" / "entity_reads.py",
        root / "falkor_backend" / "backend_reads.py",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"ORDER BY[^\n]*symbol_line[^\n]*", text):
            assert "sym.name" in match.group(0), f"{path.name}: {match.group(0)}"
