"""Suppression provenance reaches memories whose assertions are grounded on a user turn (#1252).

Production assertions name a ``TurnEvidence.turn_id``, not an Episodic uuid. The turn's projection is
minted with the real writer here, because a seed with matching Episodic uuids hid the broken join.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.scalar_view_suppression import plan_view_suppression
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.replaced_value_match import mark_replaced_value_rows

pytestmark = pytest.mark.online

Store = Neo4jRepository | FalkorLiteRepository
QUESTION = "How many rare coins do I own right now?"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "suppression-turn-source.rdb")
    try:
        yield repo
    finally:
        repo.close()


@dataclass
class Graph:
    store: Store
    ns: str
    tag: str

    def id(self, name: str) -> str:
        return f"{self.tag}-{name}"

    def run(self, query: str, **params: Any) -> list[dict[str, Any]]:
        return self.store.execute(query, {"tag": self.tag, "ns": self.ns, **params})

    def rows(self, *names: str, namespace: str | None = None) -> list[dict[str, Any]]:
        return build_graph_backend(self.store).suppressible_provenance(
            namespace=self.ns if namespace is None else namespace,
            candidate_uuids=[self.id(name) for name in names or ("memory",)],
        )


def _seed(store: Store, *, ns: str | None = None, turn_ns: str | None = None, twin: bool = True) -> Graph:
    """An old turn (20 coins) whose episode mentions ``memory``, and a newer turn (37 coins).

    With ``twin`` the projection resolved to a separate episode, and only that episode has MENTIONS.
    """
    tag = "turn-source-" + uuid4().hex
    g = Graph(store, tag if ns is None else ns, tag)
    ts = "$at" if isinstance(store, FalkorLiteRepository) else "datetime($at)"
    for name, value, year in (("old", "20", 2020), ("head", "37", 2021)):
        g.run(
            f"""
            CREATE (:TurnEvidence {{turn_id: $turn, namespace: $turn_ns, role: 'user', declarant: 'user',
                                    text: 'I own ' + $value + ' rare coins'}})
            CREATE (:TypedAssertion {{assertion_id: $turn + '-a', namespace: $ns, episode_uuid: $turn,
                subject_uuid: $tag + '-subject', subject_display: 'user', attribute: 'owned', scope: '',
                value_kind: 'count', unit: '', operation: 'absolute', value_json: $value,
                stated_span: 'I own ' + $value + ' rare coins', evidence_tier: 'user',
                valid_at: {ts}, superseded: false}})
            """,
            turn=g.id(name), value=value, turn_ns=g.ns if turn_ns is None else turn_ns,
            at=encode_instant(datetime(year, 1, 1, tzinfo=UTC)),
        )
    projection = MemoryGraphAdapter(neo4j=store).create_evidence_projection(
        turn_evidence_uuid=g.id("old"), projection_uuid=g.id("projection"), name="p",
        session_id="s", user_id="u", namespace=None,
    )
    assert projection == g.id("projection")
    g.run(
        """
        CREATE (:Entity {uuid: $tag + '-memory', group_id: $ns, name: 'user owns 20 rare coins'})
        CREATE (:Entity {uuid: $tag + '-other', group_id: $ns, name: 'Dana is a nurse'})
        CREATE (:Entity {uuid: $tag + '-view', group_id: $ns, view_kind: 'scalar_state', view_current: true,
                         view_subject_uuid: $tag + '-subject', ss_attribute: 'owned', ss_scope: '',
                         ss_kind: 'count', ss_unit: ''})
        """
    )
    mentioning = g.id("projection")
    if twin:
        mentioning = g.id("twin")
        g.run("CREATE (:Episodic {uuid: $twin, group_id: $ns})", twin=mentioning)
    g.run(
        "MATCH (p:Episodic {uuid: $tag + '-projection'}) "
        "SET p.resolved_episode_uuid = $mentioning, p.processing_state = 'READY'",
        mentioning=mentioning,
    )
    g.run(
        "MATCH (e:Episodic {uuid: $mentioning}) MATCH (n:Entity) "
        "WHERE n.uuid IN [$tag + '-memory', $tag + '-other'] CREATE (e)-[:MENTIONS]->(n)",
        mentioning=mentioning,
    )
    return g


@pytest.mark.parametrize("twin", [True, False], ids=["resolved_episode", "projection_itself"])
def test_turn_grounded_assertion_reaches_the_memory_once(store: Store, twin: bool) -> None:
    (row,) = _seed(store, twin=twin).rows()
    assert (row["stale_value"], row["view_value"]) == ("20", "37")
    assert row["candidate_uuid"].endswith("-memory") and row["is_sole_current"] is True


def test_two_mentioning_episodes_of_one_turn_give_one_row(store: Store) -> None:
    g = _seed(store)
    g.run("MATCH (p:Episodic {uuid: $tag + '-projection'}) MATCH (n:Entity {uuid: $tag + '-memory'}) "
          "CREATE (p)-[:MENTIONS]->(n)")
    assert len(g.rows()) == 1


def test_only_the_memory_of_the_old_value_is_marked(store: Store) -> None:
    """The link covers everything the message named; the memory's own text decides."""
    g = _seed(store)
    rows = g.rows("memory", "other")
    assert {row["candidate_uuid"] for row in rows} == {g.id("memory"), g.id("other")}
    texts = {g.id("memory"): "user owns 20 rare coins", g.id("other"): "Dana is a nurse"}
    plan = plan_view_suppression(QUESTION, mark_replaced_value_rows(QUESTION, rows, texts), texts)
    assert plan.suppressed_uuids == {g.id("memory")}


@pytest.mark.parametrize("change", [
    "CREATE (:ErasureMarker {subject_uuid: $tag + '-old'})",
    "CREATE (:ErasureMarker {subject_uuid: $tag + '-projection'})",
    "CREATE (:ErasureMarker {subject_uuid: $tag + '-twin'})",
    "MATCH (t:TurnEvidence {turn_id: $tag + '-old'}) SET t.evidence_quarantined = true",
    "MATCH (t:TurnEvidence {turn_id: $tag + '-old'}) DETACH DELETE t",
    "MATCH (t:TurnEvidence {turn_id: $tag + '-old'}) SET t.namespace = $tag + '-elsewhere'",
    "MATCH (p:Episodic {uuid: $tag + '-projection'}) SET p.evidence_quarantined = true",
    "MATCH (p:Episodic {uuid: $tag + '-projection'}) SET p.namespace = $tag + '-elsewhere'",
], ids=["turn_erased", "receipt_erased", "episode_erased", "turn_withheld", "turn_missing",
        "turn_other_namespace", "receipt_withheld", "receipt_other_namespace"])
def test_an_unusable_source_closes_the_turn_route(store: Store, change: str) -> None:
    g = _seed(store)
    assert len(g.rows()) == 1
    g.run(change)
    assert g.rows() == []


@pytest.mark.parametrize("change", [
    "MATCH (p:Episodic {uuid: $tag + '-projection'}) DETACH DELETE p",
    "CREATE (:ErasureMarker {subject_uuid: $tag + '-projection'})",
    "MATCH (t:TurnEvidence {turn_id: $tag + '-old'}) SET t.evidence_quarantined = true",
], ids=["no_receipt", "receipt_erased", "turn_withheld"])
def test_an_assertion_naming_the_episode_itself_needs_no_turn(store: Store, change: str) -> None:
    g = _seed(store)
    g.run("MATCH (a:TypedAssertion {assertion_id: $tag + '-old-a'}) SET a.episode_uuid = $tag + '-twin'")
    g.run(change)
    assert len(g.rows()) == 1


def test_a_withdrawn_reading_counts_only_when_it_names_the_episode(store: Store) -> None:
    g = _seed(store)
    g.run("MATCH (a:TypedAssertion {assertion_id: $tag + '-old-a'}) SET a.superseded = true")
    assert g.rows() == []
    g.run("MATCH (a:TypedAssertion {assertion_id: $tag + '-old-a'}) SET a.episode_uuid = $tag + '-twin'")
    assert len(g.rows()) == 1


def test_the_view_says_what_is_true_now(store: Store) -> None:
    """The latest stated value is not the current one when a later change was counted in."""
    g = _seed(store)
    at = "$at" if isinstance(store, FalkorLiteRepository) else "datetime($at)"
    g.run(f"MATCH (v:Entity {{uuid: $tag + '-view'}}) SET v.ss_value = '20', v.ss_display = '20', v.valid_at = {at}",
          at=encode_instant(datetime(2022, 1, 1, tzinfo=UTC)))
    (row,) = g.rows()
    assert (row["view_value"], row["current_value"], row["current_display"]) == ("37", "20", "20")
    assert row["current_valid_at"].startswith("2022-01-01") and row["view_valid_at"].startswith("2021-01-01")


def test_an_agent_memory_admitted_on_the_turn_is_not_the_turn(store: Store) -> None:
    g = _seed(store)
    g.run(
        """
        MATCH (t:TurnEvidence {turn_id: $tag + '-old'})
        CREATE (e:Episodic {uuid: $tag + '-agent', group_id: $ns})-[:ADMITTED_ON]->(t)
        CREATE (e)-[:MENTIONS]->(:Entity {uuid: $tag + '-agent-memory', group_id: $ns, name: 'agent note'})
        """
    )
    assert g.rows("agent-memory") == []


@pytest.mark.parametrize(("ns", "turn_ns"), [("default", ""), ("", "default")])
def test_default_namespace_spellings_are_one_silo(store: Store, ns: str, turn_ns: str) -> None:
    g = _seed(store, ns=ns, turn_ns=turn_ns)
    assert len(g.rows(namespace="default")) == 1
    assert g.rows(namespace="other") == []
