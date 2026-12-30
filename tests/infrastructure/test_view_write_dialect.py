"""The View writer renders its engine differences through the dialect (#1216).

A FalkorDB repository and a FalkorDB write plan both get FalkorDB Cypher. Parameter binding in
``_execute`` is unchanged by this move and has its own tests.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.view_write_repository import ViewWriteRepositoryMixin

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class _Neo4jStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args, kwargs))
        return []


class _FalkorStore(_Neo4jStore):
    cypher_engine: ClassVar[str] = "falkor"


class _RecordingFalkorRepository(FalkorLiteRepository):
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args, kwargs))
        return []


class _FalkorWritePlan(_Neo4jStore):
    _is_falkor_write_plan: ClassVar[bool] = True


def test_neo4j_forms_and_parameters_untouched() -> None:
    store = _Neo4jStore()
    repo = ViewWriteRepositoryMixin(store)
    assert repo._embedding_expression == "$emb"
    assert repo._instant_expression(None) == "datetime()"
    assert repo._instant_expression("now") == "datetime($now)"
    params = {"now": _NOW}
    repo._execute("Q", params=params)
    assert store.calls == [("Q", (), {"params": params})]


def test_falkor_repository_gets_falkor_forms() -> None:
    repo = ViewWriteRepositoryMixin(_FalkorStore())
    assert repo._is_falkor
    assert repo._embedding_expression == "vecf32($emb)"
    assert repo._instant_expression(None) == "$view_now"
    assert repo._instant_expression("now") == "$now"


def test_a_falkor_repository_gets_falkor_text_and_falkor_bindings_together() -> None:
    store = _RecordingFalkorRepository()
    repo = ViewWriteRepositoryMixin(store)
    assert repo._instant_expression(None) == "$view_now"
    repo._execute("Q", {"now": _NOW})
    sent = store.calls[0][1][0]
    assert sent["now"] == encode_instant(_NOW)
    assert isinstance(sent["view_now"], str)


def test_falkor_write_plan_gets_falkor_cypher_but_keeps_its_parameters() -> None:
    store = _FalkorWritePlan()
    repo = ViewWriteRepositoryMixin(store)
    assert repo._is_falkor
    assert repo._embedding_expression == "vecf32($emb)"
    assert repo._instant_expression("now") == "$now"
    params = {"now": _NOW}
    repo._execute("Q", params=params)
    assert store.calls == [("Q", (), {"params": params})]
