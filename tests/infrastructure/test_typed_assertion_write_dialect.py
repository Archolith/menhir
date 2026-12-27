"""The typed assertion write mixin renders its engine differences through the dialect (#1216).

Offline counterpart of the live typed assertion suites: a recording store marked FalkorDB gets
bound instants, ``$assertion_now`` and ``vecf32``; one with no marker gets Neo4j's forms and its
parameters untouched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.typed_assertion_write_repository import TypedAssertionWriteMixin

_AS_OF = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class _Neo4jStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args, kwargs))
        return []


class _FalkorStore(_Neo4jStore):
    cypher_engine: ClassVar[str] = "falkor"


def test_instant_expressions() -> None:
    neo = TypedAssertionWriteMixin(_Neo4jStore())
    falkor = TypedAssertionWriteMixin(_FalkorStore())
    assert neo._instant_expression(None) == "datetime()"
    assert neo._instant_expression("as_of") == "datetime($as_of)"
    assert falkor._instant_expression(None) == "$assertion_now"
    assert falkor._instant_expression("as_of") == "$as_of"


def test_execute_passes_neo4j_parameters_through_unchanged() -> None:
    store = _Neo4jStore()
    params = {"as_of": _AS_OF}
    TypedAssertionWriteMixin(store)._execute("Q", params=params)
    assert store.calls == [("Q", (), {"params": params})]


@pytest.mark.parametrize("positional", [True, False])
def test_execute_binds_falkor_instants(positional: bool) -> None:
    store = _FalkorStore()
    params = {"as_of": _AS_OF, "at": None, "x": 1}
    repo = TypedAssertionWriteMixin(store)
    if positional:
        repo._execute("Q", params)
        sent = store.calls[0][1][0]
    else:
        repo._execute("Q", params=params)
        sent = store.calls[0][2]["params"]
    assert sent["as_of"] == encode_instant(_AS_OF)
    assert sent["at"] is None
    assert sent["x"] == 1
    assert isinstance(sent["assertion_now"], str)
    assert params == {"as_of": _AS_OF, "at": None, "x": 1}


@pytest.mark.parametrize(("store_cls", "vector"), [(_Neo4jStore, "row.emb"), (_FalkorStore, "vecf32(row.emb)")])
def test_backfill_writes_the_engine_vector(store_cls: type[_Neo4jStore], vector: str) -> None:
    store = store_cls()

    def execute(query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        store.calls.append((query, args, kwargs))
        if len(store.calls) == 1:
            return [{"id": "a1", "text": "span"}]
        return [{"remaining": 0}]

    store.execute = execute  # type: ignore[method-assign]
    TypedAssertionWriteMixin(store).backfill_assertion_embeddings(lambda _: [0.5], embed_version="v1")
    writes = [q for q, _, _ in store.calls if "SET a.name_embedding" in q]
    assert len(writes) == 1
    assert f"SET a.name_embedding = {vector}," in writes[0]
