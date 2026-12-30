"""The statements Graphiti 1.0.1 sends for a fenced Falkor publish still match the capture.

``PublishCapture`` tells the link saves apart by statement shape: a statement that stops
matching is not an error, it only loses the check that rolls back a publish whose links were not
written. So these tests feed the REAL statements of ``add_nodes_and_edges_bulk_tx`` (new facts
only, loaded facts only, and a mix) through a capture and assert which rows are checked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.falkordb.operations.graph_ops import FalkorGraphMaintenanceOperations
from graphiti_core.edges import EntityEdge, EpisodicEdge
from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk_tx

from menhir.infrastructure import falkor_publish as fp

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _fact(uuid: str, source: EntityNode, target: EntityNode, *, loaded: bool) -> EntityEdge:
    edge = EntityEdge(
        uuid=uuid, group_id="g", source_node_uuid=source.uuid, target_node_uuid=target.uuid,
        created_at=NOW, name="KNOWS", fact=f"fact {uuid}", fact_embedding=[1.0, 0.0],
        valid_at=NOW,
    )
    edge._loaded_from_store = loaded
    return edge


async def _publish(facts: list[tuple[str, bool]]) -> tuple[fp.PublishCapture, object]:
    """Run Graphiti's real bulk write against a capture; ``facts`` are (uuid, loaded)."""
    capture = fp.PublishCapture(object(), dict)
    episode = EpisodicNode(
        uuid="ep-1", name="episode", group_id="g", source=EpisodeType.text,
        source_description="test", content="hello", valid_at=NOW, created_at=NOW,
    )
    ada, bob = (
        EntityNode(uuid=uuid, name=name, group_id="g", name_embedding=[1.0, 0.0], created_at=NOW)
        for uuid, name in (("n-a", "Ada"), ("n-b", "Bob"))
    )
    mention = EpisodicEdge(
        uuid="m-1", group_id="g", source_node_uuid=episode.uuid, target_node_uuid=ada.uuid,
        created_at=NOW,
    )
    driver = SimpleNamespace(
        provider=GraphProvider.FALKORDB, graph_ops=FalkorGraphMaintenanceOperations(),
    )
    result = await add_nodes_and_edges_bulk_tx(
        capture,
        episodic_nodes=[episode],
        episodic_edges=[mention],
        entity_nodes=[ada, bob],
        entity_edges=[_fact(uuid, ada, bob, loaded=loaded) for uuid, loaded in facts],
        embedder=object(),
        driver=driver,
    )
    return capture, result


def _fact_steps(capture: fp.PublishCapture) -> list:
    return [step for step in capture.plan.steps if "entity_edges" in step.params]


def _uuids(step) -> list[str]:
    return [row["uuid"] for row in step.params["entity_edges"]]


async def test_node_saves_are_one_unwind_per_node_with_only_the_nodes_parameter() -> None:
    capture, _ = await _publish([("new-1", False)])
    node_steps = [step for step in capture.plan.steps if "nodes" in step.params]
    assert node_steps, "the entity saves must be captured"
    for step in node_steps:
        assert set(step.params) == {"nodes"}
    assert sorted(node["uuid"] for step in node_steps for node in step.params["nodes"]) == [
        "n-a", "n-b",
    ]
    assert capture._saved_entity_uuids == {"n-a", "n-b"}


async def test_new_facts_only_are_checked() -> None:
    capture, result = await _publish([("new-1", False), ("new-2", False)])
    [step] = _fact_steps(capture)
    assert _uuids(step) == ["new-1", "new-2"]
    assert (step.at_least, step.failure, step.retryable) == (2, "links_not_written", True)
    # The capture has no rows yet: the bulk write must accept None, not read it as "all deleted".
    assert result is None


async def test_loaded_facts_only_are_never_checked() -> None:
    capture, _ = await _publish([("old-1", True), ("old-2", True)])
    [step] = _fact_steps(capture)
    assert _uuids(step) == ["old-1", "old-2"]
    assert (step.at_least, step.failure, step.retryable) == (None, None, False)


async def test_a_mix_checks_the_new_facts_and_skips_the_loaded_ones() -> None:
    capture, _ = await _publish([("new-1", False), ("old-1", True), ("new-2", False)])
    checked, unchecked = _fact_steps(capture)
    assert _uuids(checked) == ["new-1", "new-2"]
    assert (checked.at_least, checked.failure, checked.retryable) == (2, "links_not_written", True)
    assert _uuids(unchecked) == ["old-1"]
    assert (unchecked.at_least, unchecked.failure, unchecked.retryable) == (None, None, False)
    # The mixed statement carries the loaded uuids on both steps, and both keep its text.
    assert checked.params["loaded_uuids"] == unchecked.params["loaded_uuids"] == ["old-1"]
    assert checked.query == unchecked.query


async def test_the_episode_mentions_are_checked() -> None:
    capture, _ = await _publish([("new-1", False)])
    [step] = [step for step in capture.plan.steps if "episodic_edges" in step.params]
    assert (step.at_least, step.failure, step.retryable) == (1, "links_not_written", True)
