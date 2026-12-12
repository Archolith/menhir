"""The engine argument of the shared Cypher fragment helpers can never be silently omitted (#1220).

The helpers render Neo4j-only syntax (``EXISTS {}``, ``COUNT {}``) unless told they run on
FalkorDB. When ``native`` had a default, a caller that forgot it sent Neo4j syntax to FalkorDB and
failed only at run time, on one engine. These offline checks make that a collection-time failure:

1. Every call to a guarded helper passes ``native=`` explicitly.
2. No function declares a defaulted ``native`` parameter, except the functions named in
   ``_DEFAULTED_NATIVE_ALLOWLIST``. The allowlist is explicit qualified names, never a pattern, and
   an entry whose default has been removed fails until the entry is deleted, so it only shrinks.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "menhir"

#: Fragment helpers whose engine argument is required and keyword-only.
GUARDED_HELPERS = frozenset({
    "view_live_provenance_cypher",
    "memory_retired_cypher",
    "default_recall_visibility_cypher",
    "destructive_retention_allowed_cypher",
    "source_retention_protected_cypher",
    "mutable_eligibility_cypher",
    "memory_recency_cypher",
    "view_provenance_live_field",
})

#: ``module path relative to src/menhir::qualified function name``. Private functions whose
#: defaulted ``native`` predates this guard; fixing one means deleting its line here.
_DEFAULTED_NATIVE_ALLOWLIST = frozenset({
    "infrastructure/erasure_fence.py::_lock_and_bump",
    "infrastructure/erasure_fence.py::_marker_cypher",
    "infrastructure/erasure_fence.py::_release_memory_body",
    "infrastructure/erasure_fence.py::_seal_memory_body",
    "infrastructure/graphiti_edge_invalidation.py::kept_conflict_statement",
    "infrastructure/graphiti_edge_invalidation.py::record_kept_conflicts_in_tx",
    "infrastructure/memory_queries_candidate.py::CandidateHydrationMixin._fetch_candidate_metadata_impl",
    "infrastructure/memory_queries_candidate.py::CandidateHydrationMixin._search_assertion_embeddings_impl",
    "infrastructure/memory_queries_episode_search.py::EpisodeEmbeddingSearchMixin._search_episode_embeddings_impl",
    "infrastructure/memory_queries_flagged.py::FlaggedLookupMixin._fetch_flagged_memories_impl",
    "infrastructure/memory_queries_flagged.py::FlaggedLookupMixin._fetch_flagged_memory_bootstrap_version_impl",
    "infrastructure/memory_queries_flagged.py::FlaggedLookupMixin._fetch_flagged_pin_counts_impl",
    "infrastructure/memory_queries_overview.py::MemoryOverviewMixin._fetch_recent_memories_impl",
    "infrastructure/memory_queries_provenance.py::MemoryProvenanceMixin._fetch_candidate_fact_edges_impl",
    "infrastructure/memory_queries_provenance.py::MemoryProvenanceMixin._fetch_result_provenance_impl",
    "infrastructure/memory_queries_provenance.py::MemoryProvenanceMixin._fetch_temporal_facts_impl",
    "infrastructure/memory_queries_rederive.py::DerivedRederiveMixin._load_derived_rederive_item_impl",
    "infrastructure/typed_assertion_models.py::_record_cypher",
})


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def omitting_calls(source: str, filename: str) -> list[str]:
    """``file:line helper`` for each guarded-helper call that has no ``native=`` keyword."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and _call_name(node) in GUARDED_HELPERS
            and not any(keyword.arg == "native" for keyword in node.keywords)
        ):
            found.append(f"{filename}:{node.lineno} {_call_name(node)}")
    return found


def defaulted_native_functions(source: str) -> list[tuple[str, int]]:
    """``(qualified name, line)`` of each function whose ``native`` parameter has a default."""
    found: list[tuple[str, int]] = []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                defaulted = {
                    a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None
                }
                positional = [*args.posonlyargs, *args.args]
                offset = len(positional) - len(args.defaults)
                defaulted |= {a.arg for a in positional[offset:]}
                if "native" in defaulted:
                    found.append((prefix + node.name, node.lineno))
                visit(node.body, prefix + node.name + ".")
            elif isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + ".")

    visit(ast.parse(source).body, "")
    return found


def _source_files() -> list[Path]:
    return sorted(_SRC.rglob("*.py"))


def test_every_guarded_helper_call_passes_native_explicitly() -> None:
    violations: list[str] = []
    for path in _source_files():
        violations += omitting_calls(
            path.read_text(encoding="utf-8"), f"{path.relative_to(_SRC).as_posix()}"
        )
    assert not violations, "guarded Cypher helper called without native=:\n" + "\n".join(violations)


def test_no_function_defaults_its_native_parameter_beyond_the_allowlist() -> None:
    seen: set[str] = set()
    violations: list[str] = []
    for path in _source_files():
        rel = path.relative_to(_SRC).as_posix()
        for name, line in defaulted_native_functions(path.read_text(encoding="utf-8")):
            key = f"{rel}::{name}"
            seen.add(key)
            if key not in _DEFAULTED_NATIVE_ALLOWLIST:
                violations.append(f"{rel}:{line} {name}")
    assert not violations, "native parameter has a default:\n" + "\n".join(violations)
    stale = sorted(_DEFAULTED_NATIVE_ALLOWLIST - seen)
    assert not stale, f"allowlist entries that no longer default native (delete them): {stale}"


def test_guarded_helpers_require_a_keyword_only_native() -> None:
    """The definitions themselves: ``native`` is keyword-only with no default."""
    defined: dict[str, ast.FunctionDef] = {}
    for path in _source_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef) and node.name in GUARDED_HELPERS:
                defined[node.name] = node
    assert set(defined) == GUARDED_HELPERS
    for name, node in defined.items():
        names = [a.arg for a in node.args.kwonlyargs]
        assert "native" in names, name
        assert node.args.kw_defaults[names.index("native")] is None, name


def test_guard_detects_a_synthetic_omission() -> None:
    bad = "def f():\n    return memory_retired_cypher('n')\n"
    assert omitting_calls(bad, "x.py") == ["x.py:2 memory_retired_cypher"]
    attr = "def f():\n    return mod.default_recall_visibility_cypher('n', include_retired=True)\n"
    assert omitting_calls(attr, "y.py") == ["y.py:2 default_recall_visibility_cypher"]
    good = "def f():\n    return memory_retired_cypher('n', native=False)\n"
    assert omitting_calls(good, "z.py") == []


def test_guard_detects_a_synthetic_defaulted_native() -> None:
    kwonly = "def a(x, *, native: bool = False):\n    pass\n"
    assert defaulted_native_functions(kwonly) == [("a", 1)]
    positional = "class C:\n    def b(self, native=True):\n        pass\n"
    assert defaulted_native_functions(positional) == [("C.b", 2)]
    required = "def c(x, *, native: bool):\n    pass\n"
    assert defaulted_native_functions(required) == []
