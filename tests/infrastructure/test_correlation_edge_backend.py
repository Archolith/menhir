"""``create_related_to_edge`` is a GraphBackend operation on both engines (#1158).

Both backends take the same defaults as ``CorrelationRepository.create_related_to_edge``,
and the repository delegates to the backend its factory built it with.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.neo4j_backend import Neo4jBackend


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, *, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return [{"edge_type": "correlation"}]


@pytest.mark.parametrize("backend_cls", [Neo4jBackend, FalkorBackend])
def test_backend_op_uses_the_repository_defaults(backend_cls: type) -> None:
    store = _Recorder()
    assert backend_cls(store).create_related_to_edge("b-uuid", "a-uuid", similarity=0.7) is True
    params = store.calls[-1][1]
    assert (params["low_uuid"], params["high_uuid"]) == ("a-uuid", "b-uuid")
    assert params["source"] == "correlation-detected"
    assert params["edge_write_namespace"] == ""


@pytest.mark.parametrize("backend_cls", [Neo4jBackend, FalkorBackend])
def test_factory_repository_delegates_to_its_backend(
    backend_cls: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = backend_cls(_Recorder())
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        backend,
        "create_related_to_edge",
        lambda *args, **kwargs: seen.append((args, kwargs)) or True,
    )
    repo = backend.correlations()
    assert isinstance(repo, CorrelationRepository)
    assert repo.create_related_to_edge("x", "y", similarity=0.9, write_namespace="ns") is True
    assert seen == [
        (("x", "y"), {"similarity": 0.9, "source": "correlation-detected", "write_namespace": "ns"})
    ]
