"""AST lint tests enforcing strict OOP isolation between Neo4j and FalkorDBLite backends."""

from __future__ import annotations

import ast
from pathlib import Path

_INFRA = Path(__file__).resolve().parents[2] / "src" / "menhir" / "infrastructure"
_NEO4J_DIR = _INFRA / "neo4j_backend"
_FALKOR_DIR = _INFRA / "falkor_backend"

# Pure Neo4j repositories that must remain 100% free of Falkor imports/branches.
_PURE_NEO4J_REPO_FILES = (
    "todo_repository.py",
    "artifact_repository.py",
    "work_artifact_repository.py",
    "personal_memory_queries.py",
    "structural_anchoring.py",
    "candidate_repository.py",
    "verifier_repository.py",
    "reversion_repository.py",
    "episode_maintenance.py",
    "typed_assertion_repair_repository.py",
    "view_projection_repair.py",
    "project_identity_binding.py",
    "evidence_publication_intents.py",
    "count_decision_repository.py",
    "turn_evidence_repository.py",
    "ingest_receipt_inventory.py",
    "build_report_queries.py",
    "consolidation_queries.py",
    "projection_lifecycle_repository_reads.py",
    "projection_lifecycle_repository_writes.py",
)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def test_neo4j_backend_and_pure_neo4j_repos_have_zero_falkor_references() -> None:
    assert _NEO4J_DIR.is_dir()
    files = list(sorted(_NEO4J_DIR.rglob("*.py"))) + [
        _INFRA / name for name in _PURE_NEO4J_REPO_FILES
    ]
    violations: list[str] = []
    for py in files:
        assert py.is_file(), f"Missing expected Neo4j repo file: {py}"
        mods = _imported_modules(py)
        for m in mods:
            if "falkor" in m.lower():
                violations.append(f"{py.name}: forbidden import {m!r}")
        src = py.read_text(encoding="utf-8")
        if "is_falkor(" in src or "FalkorLiteRepository" in src or "falkor_queries" in src:
            violations.append(f"{py.name}: forbidden Falkor dispatch reference")
    assert not violations, "Neo4j repositories must be self-contained:\n" + "\n".join(violations)


def test_falkor_backend_has_zero_neo4j_backend_or_driver_imports() -> None:
    assert _FALKOR_DIR.is_dir()
    violations: list[str] = []
    for py in sorted(_FALKOR_DIR.rglob("*.py")):
        mods = _imported_modules(py)
        for m in mods:
            if m.startswith("menhir.infrastructure.neo4j_backend") or m in {
                "neo4j",
                "menhir.infrastructure.neo4j",
            }:
                violations.append(f"{py.name}: forbidden Neo4j import {m!r}")
    assert not violations, "Falkor backend must be self-contained:\n" + "\n".join(violations)


def test_legacy_falkor_queries_package_is_removed() -> None:
    assert not (_INFRA / "falkor_queries").exists(), (
        "Legacy procedural falkor_queries/ package must not exist; use falkor_backend/ OOP classes"
    )
