"""Static guard: namespace-erase predicate callers bind $namespace_key."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

FILES = [
    SRC / "menhir" / "infrastructure" / "memory_queries_namespace_erase.py",
    SRC / "menhir" / "infrastructure" / "neo4j_backend" / "backend_reads.py",
    SRC / "menhir" / "infrastructure" / "falkor_backend" / "schema_namespaces.py",
    SRC / "menhir" / "infrastructure" / "memory_queries_core.py",
]

PREDICATE_NAMES = [
    "NAMESPACE_ERASE_PREDICATE",
    "_NAMESPACE_ERASE_PREDICATE_NATIVE",
    "namespace_erase_predicate",
    "_namespace_doomed_prefix",
]

EXPECTED_USERS = {
    "src/menhir/infrastructure/memory_queries.py",
    "src/menhir/infrastructure/memory_queries_core.py",
    "src/menhir/infrastructure/memory_queries_namespace_erase.py",
    "src/menhir/infrastructure/neo4j_backend/backend_reads.py",
    "src/menhir/infrastructure/falkor_backend/schema_namespaces.py",
}

EXECUTE_ATTRS = {"execute", "_execute_erasure"}


def _source_files_containing_predicate_names() -> list[Path]:
    users: list[Path] = []
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if any(name in text for name in PREDICATE_NAMES):
            users.append(path)
    return users


def _predicate_call_segments(source: str) -> list[str]:
    """Return source text of execute/_execute_erasure calls that reference a predicate name."""
    segments: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in EXECUTE_ATTRS
        ):
            segment = ast.get_source_segment(source, node) or ""
            if any(name in segment for name in PREDICATE_NAMES):
                segments.append(segment)
    return segments


def _definition_source(name: str, core_source: str, falkor_source: str) -> str:
    if name in {
        "NAMESPACE_ERASE_PREDICATE",
        "_NAMESPACE_ERASE_PREDICATE_NATIVE",
        "namespace_erase_predicate",
    }:
        return core_source
    if name == "_namespace_doomed_prefix":
        return falkor_source
    return ""


def test_grep_src_users_are_only_the_known_files():
    users = {path.relative_to(ROOT).as_posix() for path in _source_files_containing_predicate_names()}
    assert users == EXPECTED_USERS


@pytest.mark.parametrize("path", FILES)
def test_namespace_erase_execute_calls_bind_namespace_key(path):
    source = path.read_text(encoding="utf-8", errors="ignore")
    core_source = (SRC / "menhir" / "infrastructure" / "memory_queries_core.py").read_text(
        encoding="utf-8", errors="ignore"
    )
    falkor_source = (
        SRC / "menhir" / "infrastructure" / "falkor_backend" / "schema_namespaces.py"
    ).read_text(encoding="utf-8", errors="ignore")

    segments = _predicate_call_segments(source)
    if path.name == "memory_queries_core.py":
        # Core defines the predicate text; it has no execute call of its own.
        assert "$namespace_key" in core_source
        return

    assert segments, f"No predicate execute call found in {path}"
    for segment in segments:
        assert '"namespace_key"' in segment or "'namespace_key'" in segment, segment
        for name in PREDICATE_NAMES:
            if name in segment:
                definition = _definition_source(name, core_source, falkor_source)
                assert definition, name
                assert "$namespace_key" in definition, f"{name} predicate text lacks $namespace_key"
