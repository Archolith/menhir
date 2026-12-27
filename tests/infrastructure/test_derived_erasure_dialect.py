"""Derived-erasure Cypher is rendered through the dialect at the source (#1220), offline."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.memory_queries import MemoryQueryRepository as Repo

_NEO4J_ONLY = ("elementId(", "datetime()", "toStringOrNull(", "REMOVE x[k]", "REMOVE e[k]")
_NAMES = ["edge_call", "entity_call", "edge_only", "edge_only_scoped", "raw_only", "raw_only_scoped"]


def _every_form(dialect):
    return {
        "edge_call": Repo._derived_edge_call(dialect),
        "entity_call": Repo._derived_entity_call(dialect),
        "edge_only": Repo._derived_edge_only_statement(dialect),
        "edge_only_scoped": Repo._derived_edge_only_scoped_statement(dialect),
        "raw_only": Repo._derived_raw_capture_only_statement(dialect),
        "raw_only_scoped": Repo._derived_raw_capture_only_scoped_statement(dialect),
    }


@pytest.mark.parametrize("name", _NAMES)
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


@pytest.mark.parametrize("name", _NAMES)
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


@pytest.mark.parametrize("name", ["raw_only", "raw_only_scoped"])
@pytest.mark.parametrize("dialect", [NEO4J, FALKOR], ids=["neo4j", "falkor"])
def test_absent_raw_capture_forms_record_a_receipt(dialect, name: str) -> None:
    """A target that is gone still reports what the raw-capture pass deleted and flagged."""
    text = _every_form(dialect)[name]
    assert "FOREACH (_receipt IN CASE WHEN $receipt_op IS NOT NULL" in text
    assert "MERGE (receipt:ErasurePurgeReceipt {op_id: $receipt_op" in text
    assert text.index("ErasurePurgeReceipt") < text.index("RETURN unknown_n AS derived_unknown")


def test_only_the_scoped_raw_capture_form_filters_the_caller_namespace() -> None:
    scoped = _every_form(NEO4J)["raw_only_scoped"]
    unscoped = _every_form(NEO4J)["raw_only"]
    for text in (scoped, unscoped):
        assert "__" not in text.replace("__typename", ""), "an unfilled template slot"
        assert "AND (rc.uuid IS NULL OR NOT rc.uuid IN $erased_uuids)" in text
    assert Repo._DERIVED_ENTITY_NS_FILTER.replace("e.", "rc.") in scoped
    assert Repo._DERIVED_ENTITY_NS_FILTER.replace("e.", "rc.") not in unscoped
    assert "coalesce(rc.namespace, rc.group_id" not in unscoped


class _AbsentTargetRepo(Repo):
    """A repository whose graph answers each absent-target statement by its content."""

    def __init__(self, rows):
        super().__init__(Mock())
        self._edge_row, self._raw_row = rows
        self.statements: list[str] = []

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        return []

    def _execute_erasure(self, query, *args, attempt=None, require_listed=False, **kwargs):
        self.statements.append(query)
        if "rc.raw_capture_for" in query and "nobody" in query:
            return [dict(self._raw_row)]
        if "fe:RELATES_TO" in query and "nobody" not in query:
            return [dict(self._edge_row)]
        return []


def test_absent_target_merge_never_reports_a_deleted_uuid_as_flagged() -> None:
    edge_row = {
        "edges_deleted_uuids": ["edge-1"],
        "edges_flagged_uuids": ["edge-1", "edge-2"],
        "conflicts_deleted": 1,
        "holders_flagged_uuids": ["raw-1", "holder-1"],
    }
    raw_row = {
        "entities_deleted_uuids": ["raw-1"],
        "entities_flagged_uuids": ["raw-1", "holder-2"],
        "dropped_edge_uuids": ["edge-1", "edge-3"],
        "dropped_conflicts_deleted": 2,
    }
    repo = _AbsentTargetRepo([edge_row, raw_row])
    out = repo.delete_memory_with_scalar_cascade(
        "gone", operation_id="op", erased_uuids=["gone"], receipt_op="journal"
    )
    assert out["derived_entities_deleted_uuids"] == ["raw-1"]
    assert out["derived_entities_deleted"] == 1
    assert out["derived_entities_flagged_uuids"] == ["holder-1", "holder-2"]
    assert out["derived_entities_flagged"] == 2
    assert out["derived_edges_deleted_uuids"] == ["edge-1", "edge-3"]
    assert out["derived_edges_deleted"] == 2
    assert out["derived_edges_flagged_uuids"] == ["edge-2"]
    assert out["derived_edges_flagged"] == 1
    assert out["derived_conflicts_deleted"] == 3
    assert out["touched"] is False
