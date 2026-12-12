"""Guard tests for the typed GraphBackend repository contracts.

The contracts in ``graph_repository_contracts`` mirror the Neo4j public APIs
exactly. These tests fail if a Neo4j repository gains or changes a public
method without the contract following, if a GraphBackend accessor regresses
to ``Any``, or if importing the contracts closes an import cycle.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, get_type_hints

import pytest

from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.graph_repository_contracts import (
    CandidateRepositoryContract,
    TodoRepositoryContract,
    VerifierRepositoryContract,
    ViewProjectionRepairRepositoryContract,
)
from menhir.infrastructure.todo_repository import TodoRepository
from menhir.infrastructure.verifier_repository import VerifierRepository
from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository

ACCESSORS = {
    "todos": TodoRepositoryContract,
    "candidates": CandidateRepositoryContract,
    "verifiers": VerifierRepositoryContract,
    "view_projection_repairs": ViewProjectionRepairRepositoryContract,
}

NEO4J_PAIRS = [
    (CandidateRepositoryContract, CandidateRepository),
    (VerifierRepositoryContract, VerifierRepository),
    (TodoRepositoryContract, TodoRepository),
    (ViewProjectionRepairRepositoryContract, ViewProjectionRepairRepository),
]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _public_signatures(cls: type) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in vars(cls).items()
        if not name.startswith("_") and inspect.isfunction(member)
    }


def _normalized(signature: inspect.Signature) -> tuple[object, ...]:
    def annotation(value: object) -> str:
        if value is inspect.Parameter.empty:
            return ""
        return "".join(str(value).split())

    params = tuple(
        (
            param.name,
            param.kind,
            param.default,
            annotation(param.annotation),
        )
        for param in signature.parameters.values()
    )
    return params, annotation(signature.return_annotation)


def _assert_signature_parity(contract: type, implementation: type) -> None:
    contract_sigs = _public_signatures(contract)
    impl_sigs = _public_signatures(implementation)
    assert set(contract_sigs) == set(impl_sigs), (
        f"{contract.__name__} vs {implementation.__name__}: "
        f"contract-only={sorted(set(contract_sigs) - set(impl_sigs))} "
        f"implementation-only={sorted(set(impl_sigs) - set(contract_sigs))}"
    )
    for name in sorted(contract_sigs):
        assert _normalized(contract_sigs[name]) == _normalized(impl_sigs[name]), (
            f"{implementation.__name__}.{name} signature differs from "
            f"{contract.__name__}.{name}: "
            f"{impl_sigs[name]} != {contract_sigs[name]}"
        )


def _run_fresh_import(code: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src")
        + os.pathsep
        + os.environ.get("PYTHONPATH", ""),
    }
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_graph_backend_accessors_return_contracts_not_any() -> None:
    for accessor, contract in ACCESSORS.items():
        hints = get_type_hints(getattr(GraphBackend, accessor))
        assert hints["return"] is contract
        assert hints["return"] is not Any


def test_concrete_backend_accessors_return_contracts_not_any() -> None:
    # The classes callers actually hold: an ``Any`` override here would silently
    # undo the base-class typing above (#1257).
    from menhir.infrastructure.falkor_backend import FalkorBackend
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    for backend_cls in (Neo4jBackend, FalkorBackend):
        for accessor, contract in ACCESSORS.items():
            hints = get_type_hints(getattr(backend_cls, accessor))
            assert hints["return"] is contract, (backend_cls.__name__, accessor)
            assert hints["return"] is not Any


@pytest.mark.parametrize(("contract", "implementation"), NEO4J_PAIRS)
def test_neo4j_repositories_match_contract_signatures(
    contract: type, implementation: type
) -> None:
    _assert_signature_parity(contract, implementation)


@pytest.mark.parametrize(("contract", "implementation"), NEO4J_PAIRS)
def test_neo4j_repositories_satisfy_contracts_at_runtime(
    contract: type, implementation: type
) -> None:
    instance = implementation.__new__(implementation)
    assert isinstance(instance, contract)
    assert not isinstance(object(), contract)


def test_falkor_repositories_satisfy_contracts_at_runtime() -> None:
    from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
        FalkorCandidateRepository,
        FalkorVerifierRepository,
    )
    from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
        FalkorViewProjectionRepairRepository,
    )
    from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
        FalkorTodoRepository,
    )

    pairs = [
        (CandidateRepositoryContract, FalkorCandidateRepository),
        (VerifierRepositoryContract, FalkorVerifierRepository),
        (TodoRepositoryContract, FalkorTodoRepository),
        (ViewProjectionRepairRepositoryContract, FalkorViewProjectionRepairRepository),
    ]
    for contract, implementation in pairs:
        instance = implementation.__new__(implementation)
        assert isinstance(instance, contract), implementation.__name__


@pytest.mark.parametrize(
    "code",
    [
        "import menhir.infrastructure.graph_repository_contracts; "
        "import menhir.infrastructure.graph_backend; print('ok')",
        "import menhir.infrastructure.graph_backend; "
        "import menhir.infrastructure.graph_repository_contracts; print('ok')",
        "import menhir.infrastructure.view_projection_repair; "
        "import menhir.infrastructure.graph_backend; print('ok')",
    ],
)
def test_contracts_import_without_cycle_in_fresh_interpreter(code: str) -> None:
    result = _run_fresh_import(code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_contracts_module_imports_no_backend_implementation_at_runtime() -> None:
    code = (
        "import sys\n"
        "import menhir.infrastructure.graph_repository_contracts\n"
        "forbidden = [\n"
        "    'menhir.infrastructure.graph_backend',\n"
        "    'menhir.infrastructure.neo4j',\n"
        "    'menhir.infrastructure.neo4j_backend',\n"
        "    'menhir.infrastructure.falkor_backend',\n"
        "    'menhir.infrastructure.candidate_repository',\n"
        "    'menhir.infrastructure.verifier_repository',\n"
        "    'menhir.infrastructure.todo_repository',\n"
        "    'menhir.infrastructure.view_projection_repair',\n"
        "]\n"
        "loaded = [name for name in forbidden if name in sys.modules]\n"
        "assert not loaded, loaded\n"
        "print('ok')\n"
    )
    result = _run_fresh_import(code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
