"""Ratchet: every Cypher writer that sets processing_state READY/FAILED restamps processing_completed_at.

Binding invariant (#469): a Graphiti coverage receipt is bound to ``processing_completed_at``. A
READY/FAILED writer that does not move that timestamp would leave an old receipt looking current,
so a stale outcome would read as fresh. Only SET assignments count; WHERE/CASE reads do not.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "menhir"

# processing_state = 'READY' | 'FAILED'  or  processing_state = CASE ... 'READY'|'FAILED' ...
_ASSIGN = re.compile(
    r"\b\w+\.processing_state\s*=\s*(?:'(?:READY|FAILED)'|\"(?:READY|FAILED)\""
    r"|CASE\b[^,]*?'(?:READY|FAILED)')"
)
_CLOCK = r"(?:datetime\(\)|\$now\b|\$episode_now\b|now\b|\{[^}]*(?:clock_expression|now_expression)\})"
_STAMP = re.compile(
    rf"processing_completed_at\s*=\s*(?:{_CLOCK}|CASE\b[^,]*?THEN\s+{_CLOCK})"
)

# Writers the scan must find, so the ratchet cannot silently match nothing.
_KNOWN_WRITER_FILES = {
    "infrastructure/episode_lifecycle_core.py",
    "infrastructure/episode_lifecycle_evidence.py",
    "infrastructure/episode_lifecycle_processing.py",
    "infrastructure/episode_lifecycle_ready.py",
    "infrastructure/episode_maintenance.py",
    "infrastructure/memory_queries_erasure.py",
    "infrastructure/cypher.py",
}


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _enclosing_call(node: ast.AST, parents: dict[ast.AST, ast.AST], names: set[str]) -> ast.Call | None:
    cur: ast.AST | None = parents.get(node)
    while cur is not None:
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute) and cur.func.attr in names:
            return cur
        cur = parents.get(cur)
    return None


def _is_set_assignment(text: str, start: int, in_set_call: bool, in_where_call: bool) -> bool:
    if in_where_call:
        return False
    prefix = text[:start]
    line_prefix = prefix.rsplit("\n", 1)[-1].strip()
    if prefix.strip() == "" and in_set_call:
        return True  # tuple item handed to Cypher().set(...)
    if not re.search(r"\bSET\b", prefix):
        return False
    return line_prefix == "" or line_prefix.upper().endswith("SET") or line_prefix.endswith(",")


def _writers() -> Iterator[tuple[str, int, str]]:
    """Yield (relative file, line, region text) for each READY/FAILED SET assignment."""
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "processing_state" not in source:
            continue
        tree = ast.parse(source)
        parents = _parents(tree)
        rel = path.relative_to(SRC).as_posix()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            text = node.value
            set_call = _enclosing_call(node, parents, {"set"})
            where_call = _enclosing_call(node, parents, {"where", "where_if"})
            for m in _ASSIGN.finditer(text):
                if not _is_set_assignment(text, m.start(), set_call is not None, where_call is not None):
                    continue
                line = node.lineno + text.count("\n", 0, m.start())
                if set_call is not None and text.strip().startswith(m.group(0)[:20]):
                    region = ast.get_source_segment(source, set_call) or ""
                elif isinstance(parents.get(node), ast.JoinedStr):
                    region = ast.get_source_segment(source, parents[node]) or text
                else:
                    region = text
                yield rel, line, region


def test_ratchet_finds_known_writers() -> None:
    found = {rel for rel, _, _ in _writers()}
    missing = _KNOWN_WRITER_FILES - found
    assert not missing, f"ratchet matched no READY/FAILED writer in {sorted(missing)}"
    lifecycle = [w for w in _writers() if w[0].startswith("infrastructure/episode_lifecycle")]
    assert len(lifecycle) >= 4


def test_ratchet_matcher_distinguishes_writes_from_reads() -> None:
    def at(text: str, in_set: bool = False, in_where: bool = False) -> bool:
        return _is_set_assignment(text, text.index("n.processing_state"), in_set, in_where)

    assert at("SET n.processing_state = 'READY'")
    assert at("SET n.a = 1, n.processing_state = 'FAILED'")
    assert not at("WHERE n.processing_state = 'READY'")
    assert not at("SET n.a = 1 WHERE x AND n.processing_state = 'READY'")
    assert at("n.processing_state = 'FAILED'", in_set=True)
    assert not at("n.processing_state = 'FAILED'", in_where=True)


def test_every_ready_failed_writer_restamps_processing_completed_at() -> None:
    offenders = [
        f"{rel}:{line}" for rel, line, region in _writers() if _STAMP.search(region) is None
    ]
    assert not offenders, (
        "READY/FAILED writers must also SET processing_completed_at = datetime() "
        f"(coverage receipts bind to it): {offenders}"
    )


@pytest.mark.parametrize(
    "region",
    ["SET n.processing_state = 'READY', n.processing_stage = 'ready'"],
)
def test_stamp_matcher_rejects_writer_without_restamp(region: str) -> None:
    assert _STAMP.search(region) is None
    assert _STAMP.search(region + ", n.processing_completed_at = datetime()") is not None
