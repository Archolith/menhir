"""Synthetic proof graph and public query contracts."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.domain.impact import Reference, SnapshotAdapter, reverse_impact
from menhir.infrastructure.lean_impact import lean_impact
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.mcp.tools.recall.query_structure import (
    QueryStructureTool,
    _format_theorem_impact,
)
from tests.mcp.error_contract import text_of

pytestmark = pytest.mark.unit
BASE = "Demo.lean::Demo.base"
CLIENT = "Demo.lean::Demo.client"


def graph(complete=True):
    return SnapshotAdapter(
        scope="synthetic checked declarations",
        revision="one",
        keys=[BASE, "helper", "other", CLIENT, "control", "top"],
        references=[
            Reference("helper", BASE, "uses", False),
            Reference("other", BASE, "uses"),
            Reference(CLIENT, "helper", "uses"),
            Reference(CLIENT, "other", "uses"),
            Reference("top", CLIENT, "uses"),
            Reference(BASE, "top", "uses"),
        ],
        complete=complete,
    )


def test_shortest_paths_through_hidden_helpers_diamond_cycle_and_control() -> None:
    result = reverse_impact(graph(), BASE)
    assert result["status"] == "complete"
    assert result["count"] == 3 and result["direct"] == 1
    assert [(w["caller"], w["distance"]) for w in result["witnesses"]] == [
        ("other", 1),
        (CLIENT, 2),
        ("top", 3),
    ]
    assert f"{CLIENT} uses helper [unmapped] uses {BASE}" in _format_theorem_impact(
        result, "demo"
    )
    control = reverse_impact(graph(), "control")
    assert control["status"] == "complete" and control["count"] == 0
    assert reverse_impact(graph(), "missing")["status"] == "unavailable"
    assert reverse_impact(graph(False), "control")["status"] == "partial"
    assert reverse_impact(graph(False), BASE)["status"] == "partial"


@pytest.mark.parametrize("cap", ["nodes", "edges", "depth"])
def test_bounded(cap) -> None:
    result = reverse_impact(graph(), BASE, **{cap: 1})
    assert result["status"] == "partial"
    assert cap.rstrip("s") + " limit" in result["gaps"]
    assert reverse_impact(graph(), BASE, examples=1)["omitted"] == 2


def publication(**overrides):
    return dict(
        {
            "id": "one",
            "revision": 9,
            "claim": 3,
            "scan": 4,
            "artifact": "x",
            "generation": 4,
            "bulk": False,
            "state": "current",
            "source_generation": 4,
            "source_artifact": "x",
        },
        **overrides,
    )


def store_with(*answers):
    store = Mock(spec=Neo4jRepository)
    store.execute.side_effect = answers
    return store


def test_missing_pending_stale_and_mixed_selectors() -> None:
    for rows in (
        [],
        [publication(state="pending")],
        [publication(source_generation=2)],
        [publication(source_artifact="old")],
        [publication(), publication()],
    ):
        assert lean_impact(store_with(rows), "demo", [BASE])["status"] == "unavailable"
    assert (
        StructureGraphWriter(object()).query_blast_radius("demo", [BASE])["status"]
        == "unavailable"
    )
    with pytest.raises(ValueError):
        lean_impact(store_with(), "demo", [BASE, CLIENT])
    with pytest.raises(ValueError):
        StructureGraphWriter(store_with()).query_affected_tests("demo", [BASE])


def test_publication_changes_discard_results() -> None:
    db = store_with([publication()], [], [publication(revision=10)])
    answer = lean_impact(db, "demo", [BASE])
    assert answer["status"] == "unavailable" and "count" not in answer


def test_skips_old_rows_and_qualifies_empty() -> None:
    row = publication(caller=CLIENT, dependency=BASE, state="pending")
    db = store_with([publication()], [row], [publication()])
    result = lean_impact(db, "demo", [BASE])
    assert result["count"] == 0
    assert "Inconclusive" in _format_theorem_impact(result, "demo")


def test_tool_reads_local_projection_through_existing_backend() -> None:
    anchor = publication(bulk=True, source_revision="src", export_revision="export")
    edge = publication(caller=CLIENT, dependency=BASE, source_artifact=None)
    db = store_with([anchor], [edge], [], [anchor])
    writer = StructureGraphWriter(db)
    backend = Mock()

    async def query(project, kind, params=None):
        if kind == "projects":
            return [{"name": "demo", "files_indexed": 1}]
        assert kind == "blast_radius"
        return writer.query_blast_radius(project, **params)

    backend.query_structure = AsyncMock(side_effect=query)
    tool = QueryStructureTool()
    tool.get_backend = Mock(return_value=backend)
    answer = text_of(
        asyncio.run(tool.execute(query_type="blast_radius", project="demo", path=BASE))
    )
    assert "projected across revisions" in answer
    assert f"{CLIENT} uses {BASE}" in answer
    assert "1 direct" in answer
    assert db.execute.call_args_list[1].args[1]["id"] == "one"
    assert db.execute.call_args_list[1].args[1]["keys"] == [BASE]
