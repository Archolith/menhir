"""AST lint tests enforcing strict OOP isolation between Neo4j and FalkorDBLite backends."""

from __future__ import annotations

import ast
from pathlib import Path

_INFRA = Path(__file__).resolve().parents[2] / "src" / "menhir" / "infrastructure"
_BASE_DIR = _INFRA / "base"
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
    "consolidation_queries_core.py",
    "consolidation_queries_maintenance.py",
    "consolidation_queries_decay.py",
    "consolidation_queries_session.py",
    "consolidation_queries_conflict_status.py",
    "consolidation_queries_conflict_bridges.py",
    "consolidation_queries_resolve.py",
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


def test_base_repositories_are_backend_neutral() -> None:
    if not _BASE_DIR.is_dir():
        return
    violations: list[str] = []
    for py in sorted(_BASE_DIR.rglob("*.py")):
        mods = _imported_modules(py)
        for m in mods:
            if (
                "falkor" in m.lower()
                or m == "neo4j"
                or m.startswith("neo4j.")
                or m.startswith("menhir.infrastructure.neo4j")
            ):
                violations.append(f"{py.name}: forbidden backend import {m!r}")
    assert not violations, "Base repositories must be backend-neutral:\n" + "\n".join(violations)


def test_falkor_backend_satisfies_neo4j_backend_public_method_contract() -> None:
    import inspect

    from menhir.infrastructure.falkor_backend import FalkorBackend
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    class _DummyStore:
        pass

    nb = Neo4jBackend(_DummyStore())
    fb = FalkorBackend(_DummyStore())

    repo_factories = (
        "todos",
        "artifacts",
        "work_artifacts",
        "personal_memory",
        "candidates",
        "verifiers",
        "reversion",
        "episode_maintenance",
        "typed_assertion_repairs",
        "view_projection_repairs",
        "project_identity_bindings",
        "publication_intents",
        "count_decisions",
        "turn_evidence",
        "build_reports",
        "consolidation",
        "projection_lifecycle",
    )
    missing_report: list[str] = []
    param_report: list[str] = []
    for factory in repo_factories:
        nr = getattr(nb, factory)()
        fr = getattr(fb, factory)()
        n_pub = {k for k in dir(nr) if not k.startswith("_") and callable(getattr(nr, k))}
        f_pub = {k for k in dir(fr) if not k.startswith("_") and callable(getattr(fr, k))}
        missing = sorted(n_pub - f_pub)
        if missing:
            missing_report.append(f"{factory} ({type(nr).__name__} vs {type(fr).__name__}): {missing}")
            continue
        for method_name in sorted(n_pub):
            nsig = inspect.signature(getattr(nr, method_name))
            fsig = inspect.signature(getattr(fr, method_name))
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in fsig.parameters.values()):
                continue
            missing_params = [
                pname
                for pname, p in nsig.parameters.items()
                if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                and pname not in fsig.parameters
            ]
            if missing_params:
                param_report.append(f"{factory}.{method_name}: missing params {missing_params}")
    assert not missing_report, "FalkorBackend missing Neo4jBackend public methods:\n" + "\n".join(
        missing_report
    )
    assert not param_report, "FalkorBackend missing Neo4jBackend parameters:\n" + "\n".join(
        param_report
    )


def test_concrete_backends_implement_named_graph_backend_contract() -> None:
    import inspect

    from menhir.infrastructure.falkor_backend import FalkorBackend
    from menhir.infrastructure.graph_backend import GraphBackend
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    def parameters(method):
        return [
            parameter.replace(annotation=inspect.Parameter.empty)
            for parameter in inspect.signature(method).parameters.values()
        ]

    for name, contract in vars(GraphBackend).items():
        # "dialect" is derived from each backend's cypher_engine marker (#1220), never overridden.
        if name == "dialect" or name.startswith("_") or not (isinstance(contract, property) or inspect.isfunction(contract)):
            continue
        for backend in (Neo4jBackend, FalkorBackend):
            operation = f"{backend.__name__}.{name}"
            implementation = inspect.getattr_static(backend, name)
            assert implementation is not contract, f"{operation} still uses the interface stub"
            if isinstance(contract, property):
                assert isinstance(implementation, property), f"{operation} must be a property"
                assert parameters(implementation.fget) == parameters(contract.fget), operation
            else:
                assert inspect.isfunction(implementation), f"{operation} must be a method"
                assert parameters(implementation) == parameters(contract), operation
