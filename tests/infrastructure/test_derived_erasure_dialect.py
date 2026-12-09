"""Derived-erasure Cypher is rendered through the dialect at the source (#1220), offline."""

from __future__ import annotations

import pytest

from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.memory_queries import MemoryQueryRepository as Repo

_NEO4J_ONLY = ("elementId(", "datetime()", "toStringOrNull(", "REMOVE x[k]", "REMOVE e[k]")


def _every_form(dialect):
    return {
        "edge_call": Repo._derived_edge_call(dialect),
        "entity_call": Repo._derived_entity_call(dialect),
        "edge_only": Repo._derived_edge_only_statement(dialect),
        "edge_only_scoped": Repo._derived_edge_only_scoped_statement(dialect),
    }


@pytest.mark.parametrize("name", ["edge_call", "entity_call", "edge_only", "edge_only_scoped"])
def test_neo4j_forms_keep_native_constructs(name: str) -> None:
    text = _every_form(NEO4J)[name]
    assert "__" not in text.replace("__typename", ""), "an unfilled template slot"
    assert "datetime()" in text
    assert "$erasure_now" not in text


def test_neo4j_edge_and_entity_forms_have_each_construct() -> None:
    edge = _every_form(NEO4J)["edge_call"]
    entity = _every_form(NEO4J)["entity_call"]
    assert "elementId(" in edge
    assert "REMOVE x[k]" in edge
    assert "toStringOrNull(" in entity
    assert "REMOVE e[k]" in entity


@pytest.mark.parametrize("name", ["edge_call", "entity_call", "edge_only", "edge_only_scoped"])
def test_falkor_forms_have_no_neo4j_construct(name: str) -> None:
    text = _every_form(FALKOR)[name]
    for construct in _NEO4J_ONLY:
        assert construct not in text, construct
    assert "$erasure_now" in text


def test_falkor_entity_scrub_is_a_map_replace_keeping_rederive_keys() -> None:
    text = Repo._derived_entity_call(FALKOR)
    assert "SET e = {" in text
    assert "`rederive_pending`: e.`rederive_pending`" in text
    assert "`summary`: e.`summary`" in text


def test_falkor_edge_scrub_is_a_static_remove() -> None:
    assert "REMOVE x.`time_basis`, x.`time_expression`" in Repo._derived_edge_call(FALKOR)


def test_builders_are_cached_per_dialect() -> None:
    assert Repo._derived_edge_call(NEO4J) is Repo._derived_edge_call(NEO4J)
    assert Repo._derived_edge_call(NEO4J) is not Repo._derived_edge_call(FALKOR)
