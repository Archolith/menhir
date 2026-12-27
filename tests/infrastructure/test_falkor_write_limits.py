"""FalkorDB session deletes and fact-provenance writes run under the write time limit."""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend._consolidation_cypher_session import (
    delete_entities_returning_uuids_falkor,
    delete_session_nodes_falkor,
)
from menhir.infrastructure.neo4j import Neo4jTransaction
from menhir.infrastructure.publish_fence import NEW_TEXT
from menhir.infrastructure.saga_timeout import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.view_write_repository import ViewWriteRepositoryMixin
from menhir.infrastructure.view_write_repository_core import ViewWriteConflict

pytestmark = pytest.mark.unit


class _RecordingRepo:
    """Records the keyword arguments of every execute call and answers nothing."""

    def __init__(self) -> None:
        self.kwargs: list[dict[str, Any]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.kwargs.append(dict(kwargs))
        return []


def _assert_single_write_limit(repo: _RecordingRepo) -> None:
    assert len(repo.kwargs) == 1
    assert repo.kwargs[0].get("timeout_s") == SAGA_MUTATION_TIMEOUT_S


def test_delete_session_nodes_uses_saga_write_limit() -> None:
    repo = _RecordingRepo()

    assert delete_session_nodes_falkor(repo, ["a"]) == 0

    _assert_single_write_limit(repo)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"require_scope": "SESSION"},
        {"protect_retention": True},
        {"require_expired_ttl": True},
        {
            "require_scope": "SESSION",
            "protect_retention": True,
            "require_expired_ttl": True,
        },
    ],
)
def test_delete_entities_returning_uuids_uses_saga_write_limit(
    options: dict[str, Any],
) -> None:
    repo = _RecordingRepo()

    assert delete_entities_returning_uuids_falkor(repo, ["a"], **options) == []

    _assert_single_write_limit(repo)


_SUPPORT_ROW = {"stored": ["ep-1"], "present": ["ep-1"]}
_NOW = "2026-07-10T12:00:00+00:00"


class _RowRecordingGraph:
    """Records every execute call and answers with the supplied rows."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[dict[str, Any]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append({"query": query, "params": params, "kwargs": dict(kwargs)})
        return [dict(row) for row in self.rows]


def _falkor_repo(graph: _RowRecordingGraph) -> FalkorLiteRepository:
    repo = object.__new__(FalkorLiteRepository)
    repo.execute = graph.execute  # type: ignore[method-assign]
    return repo


def _neo4j_transaction(graph: _RowRecordingGraph) -> Neo4jTransaction:
    tx = object.__new__(Neo4jTransaction)
    object.__setattr__(tx, "execute", graph.execute)
    return tx


def _run_fact_provenance_write(
    method_name: str, neo4j: object,
) -> dict[str, Any]:
    views = ViewWriteRepositoryMixin(neo4j)
    writer = getattr(views, method_name)
    return writer(
        "node-1", ["ep-1"], _NOW,
        summary_template=None, refresh_props=None, namespace="ns", read_epoch=NEW_TEXT,
    )


@pytest.mark.parametrize(
    "method_name", ["_refresh_fact_provenance", "_replace_fact_provenance"]
)
def test_fact_provenance_writes_use_saga_write_limit_on_falkor(method_name: str) -> None:
    graph = _RowRecordingGraph([_SUPPORT_ROW])
    repo = _falkor_repo(graph)

    _run_fact_provenance_write(method_name, repo)

    assert len(graph.calls) == 1
    assert graph.calls[0]["kwargs"].get("timeout_s") == SAGA_MUTATION_TIMEOUT_S


@pytest.mark.parametrize(
    "method_name", ["_refresh_fact_provenance", "_replace_fact_provenance"]
)
def test_fact_provenance_writes_pass_no_statement_timeout_in_neo4j_transaction(
    method_name: str,
) -> None:
    graph = _RowRecordingGraph([_SUPPORT_ROW])
    tx = _neo4j_transaction(graph)

    _run_fact_provenance_write(method_name, tx)

    assert len(graph.calls) == 1
    assert graph.calls[0]["kwargs"].get("timeout_s") is None


def test_refused_fact_provenance_refresh_runs_diagnostics_without_timeout_on_falkor() -> None:
    graph = _RowRecordingGraph()
    repo = _falkor_repo(graph)

    with pytest.raises(ViewWriteConflict):
        _run_fact_provenance_write("_refresh_fact_provenance", repo)

    write, *diagnostics = graph.calls
    assert "MERGE (f:EvidenceNamespaceFence" in write["query"]
    assert write["kwargs"].get("timeout_s") == SAGA_MUTATION_TIMEOUT_S
    assert any("AS node_exists" in call["query"] for call in diagnostics)
    assert all(call["kwargs"].get("timeout_s") is None for call in diagnostics)
