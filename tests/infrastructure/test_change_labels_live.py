"""Change labels on messages stored by the real writers, on both engines (#1672).

Nothing here links a value to a memory by hand: the user turns, their projections and the typed values
come from the production code, and only the episode Graphiti would have written is seeded.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.recall import SourceMemory
from menhir.domain.temporal import RecallTemporalContext
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.typed_assertion_change_reads import MENTION_CAP
from menhir.services.typed_scalar_service import TypedScalarPerceptionService
from menhir.services.value_change_labels import label_recall
from tests.infrastructure.test_user_turn_suppression_live import (  # noqa: F401 - store and ns are fixtures
    NEW,
    OLD,
    OTHER,
    PRIYA,
    _say,
    ns,
    store,
)
from tests.test_value_change_labels import _memory

pytestmark = pytest.mark.online

LABEL = "user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb"
SAID = "I own 20 rare coins. Dana is a nurse. Priya owns 20 rare coins."


def _episodes(store: Any, ns: str) -> dict[str, str]:  # noqa: F811
    rows = store.execute(
        "MATCH (e:Episodic {group_id: $ns})-[:MENTIONS]->(n:Entity) RETURN n.name AS name, e.uuid AS uuid", {"ns": ns})
    return {row["name"]: row["uuid"] for row in rows}


async def _recall(store: Any, ns: str, question: str, *, as_of: str | None = None, namespace: str | None = None):  # noqa: F811
    """The memories and the messages of ``ns`` as recall would return them, labelled."""
    episodes = _episodes(store, ns)
    memories = [_memory(ns + name, "owns 20 rare coins" if name == PRIYA else name, name=name)
                for name in (OLD, NEW, OTHER, PRIYA)]
    messages = tuple(SourceMemory(episodes[name], text, "2026-01-01", .8, None)
                     for name, text in ((OLD, SAID), (NEW, "I own 37 rare coins")))
    results, sources, note = await label_recall(
        build_graph_backend(store), question, memories, messages, [], namespace=namespace or ns,
        temporal=RecallTemporalContext.capture(as_of), slot_similarity={}, phases={})
    assert note is None
    assert [(m.uuid, m.content) for m in results] == [(m.uuid, m.content) for m in memories]
    assert [s.content for s in sources] == [s.content for s in messages]
    return ({m.uuid.removeprefix(ns): [c.label for c in m.changed_values] for m in results},
            [[c.label for c in s.changed_values] for s in sources])


@pytest.mark.parametrize("question", [
    "How many rare coins do I own now?",
    "How many rare coins do I own?",
    "Do I own more rare coins than in January?",
    "How many rare coins did I own before?",
    "How many bikes do I own?",
])
async def test_the_old_value_is_labelled_whatever_the_question(store: Any, ns: str, question: str) -> None:  # noqa: F811
    memories, messages = await _recall(store, ns, question)
    assert memories == {OLD: [LABEL], NEW: [], OTHER: [], PRIYA: []}
    assert messages == [[LABEL], []]


async def test_a_question_about_a_past_date_gets_no_label(store: Any, ns: str) -> None:  # noqa: F811
    memories, messages = await _recall(store, ns, "How many rare coins did I own?", as_of="2026-01-15")
    assert not any(memories.values()) and messages == [[], []]


async def test_another_namespace_sees_nothing(store: Any, ns: str) -> None:  # noqa: F811
    memories, messages = await _recall(store, ns, "coins?", namespace="someone-else")
    assert not any(memories.values()) and messages == [[], []]


def _old_turn(store: Any, ns: str) -> str:  # noqa: F811
    return store.execute(
        "MATCH (t:TurnEvidence {namespace: $ns}) WHERE t.text STARTS WITH 'I own 20' RETURN t.turn_id AS id",
        {"ns": ns})[0]["id"]


def _changed(store: Any, ns: str, **asked: Any) -> dict[str, list[dict[str, Any]]]:  # noqa: F811
    return build_graph_backend(store).changed_values(namespace=ns, **asked)


def test_an_agents_memory_is_traced_through_the_turn_it_cites(store: Any, ns: str) -> None:  # noqa: F811
    episode = uuid4().hex
    store.execute(
        "MATCH (t:TurnEvidence {turn_id: $turn}) CREATE (e:Episodic {uuid: $e, group_id: $ns, content: 'x'}) "
        "CREATE (e)-[:ADMITTED_ON]->(t) CREATE (e)-[:MENTIONS]->(:Entity {uuid: $n, group_id: $ns, name: 'note'})",
        {"turn": _old_turn(store, ns), "e": episode, "n": "n" + episode, "ns": ns})
    found = _changed(store, ns, episode_uuids=[episode], memory_uuids=["n" + episode])
    assert {uuid: [row["current_value"] for row in rows] for uuid, rows in found.items()} == {
        episode: ["37"], "n" + episode: ["37"]}


def test_a_stated_value_is_found_by_its_own_id(store: Any, ns: str) -> None:  # noqa: F811
    rows = store.execute(
        "MATCH (a:TypedAssertion {namespace: $ns}) RETURN a.assertion_id AS id, a.value_json AS value", {"ns": ns})
    found = _changed(store, ns, assertion_ids=[row["id"] for row in rows])
    assert list(found) == [row["id"] for row in rows if row["value"] == "20"], "the current value did not change"


def test_a_memory_that_many_messages_mention_is_not_traced(store: Any, ns: str) -> None:  # noqa: F811
    asked = {"memory_uuids": [ns + OLD]}
    assert _changed(store, ns, **asked)
    store.execute(
        f"MATCH (n:Entity {{uuid: $n}}) UNWIND range(1, {MENTION_CAP}) AS i "
        "CREATE (:Episodic {uuid: $n + toString(i), group_id: $ns, content: 'x'})-[:MENTIONS]->(n)",
        {"n": ns + OLD, "ns": ns})
    assert _changed(store, ns, **asked) == {}


def test_a_retired_message_labels_nothing(store: Any, ns: str) -> None:  # noqa: F811
    """Retiring marks the queue row and the episode, not the turn, which an agent's memory may still cite."""
    episode = _episodes(store, ns)[OLD]
    store.execute(
        "MATCH (t:TurnEvidence {turn_id: $turn}) CREATE (e:Episodic {uuid: $e, group_id: $ns, content: 'x'}) "
        "CREATE (e)-[:ADMITTED_ON]->(t)", {"turn": _old_turn(store, ns), "e": "agent" + ns, "ns": ns})
    asked = {"memory_uuids": [ns + OLD], "episode_uuids": [episode, "agent" + ns]}
    assert set(_changed(store, ns, **asked)) == {ns + OLD, episode, "agent" + ns}
    store.execute(
        "MATCH (q:Episodic) WHERE q.uuid = $e OR q.resolved_episode_uuid = $e SET q.memory_retired = true", {"e": episode})
    assert _changed(store, ns, **asked) == {}


def _sell(store: Any, ns: str) -> str:  # noqa: F811
    """A later "I sold 17", folded into the current value by the real service: 37 becomes 20 on 1 March."""
    adapter = MemoryGraphAdapter(neo4j=store)
    turn = _say(adapter, ns, "I sold 17 rare coins", "2026-03-01T00:00:00Z", ["sold"])
    page = adapter.load_next_scalar_batch(ns, perceiver_version="v1")
    index = next(i for i, row in enumerate(page) if "sold" in row["content"])
    reply = json.dumps([{"episode": index, "observations": [{
        "subject": "user", "attribute": "rare_coins_owned", "scope": "", "value_kind": "count", "unit": "",
        "operation": "delta", "value": -17, "importance": "tracked", "stated_span": "I sold 17 rare coins"}]}])
    outcome = TypedScalarPerceptionService(
        adapter, adapter.scalar_state_service(), perceiver_version="v1",
    ).perceive_and_persist(
        [SimpleNamespace(uuid=row["uuid"], content=row["content"]) for row in page], lambda *_: reply,
        k=1, threshold=1.0, namespace=ns, canonical_self=True, read_epoch=adapter.read_gate_fence(ns).epoch,
        episode_reference_time={row["uuid"]: str(row["valid_at"]) for row in page}.get)
    assert outcome["bound"] == 1, outcome
    return turn


@pytest.mark.parametrize("withhold", [
    "MATCH (t:TurnEvidence {turn_id: $t}) SET t.evidence_quarantined = true",
    "CREATE (:ErasureMarker {subject_uuid: $t})",
    "MATCH (t:TurnEvidence {turn_id: $t}) DETACH DELETE t",
])
def test_a_later_value_never_rests_on_a_withheld_message(store: Any, ns: str, withhold: str) -> None:  # noqa: F811
    turn = _sell(store, ns)
    asked = {"memory_uuids": [ns + NEW]}
    (row,) = _changed(store, ns, **asked)[ns + NEW]
    assert (row["stale_value"], row["current_value"], row["current_valid_at"][:10]) == ("37", "20", "2026-03-01")
    store.execute(withhold, {"t": turn})
    assert _changed(store, ns, **asked) == {}


def test_a_value_whose_own_message_is_withheld_labels_nothing(store: Any, ns: str) -> None:  # noqa: F811
    rows = store.execute(
        "MATCH (a:TypedAssertion {namespace: $ns}) RETURN a.assertion_id AS id", {"ns": ns})
    store.execute("MATCH (t:TurnEvidence {turn_id: $t}) SET t.evidence_quarantined = true", {"t": _old_turn(store, ns)})
    assert _changed(store, ns, assertion_ids=[row["id"] for row in rows]) == {}


def test_nothing_asked_reads_nothing(store: Any) -> None:  # noqa: F811
    assert _changed(store, "empty") == {}


def test_an_existing_falkor_store_builds_the_turn_id_index(tmp_path):
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure import falkor_schema
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "existing.rdb")
    try:
        assert falkor_schema.bootstrap_phase_one(repo, schema_only=True).success
        repo.execute("DROP INDEX FOR (t:TurnEvidence) ON (t.turn_id)")
        # FalkorDB lists the old index until the replacement without this property is built.
        deadline = time.monotonic() + 10
        while falkor_schema.phase_one_schema_ready(repo, require_graphiti=False, schema_only=True):
            assert time.monotonic() < deadline, "the dropped turn_id index is still listed"
            time.sleep(0.01)
        assert falkor_schema.bootstrap_phase_one(repo, schema_only=True).success
        plan = str(repo._get_db().select_graph(repo.database).explain(
            "MATCH (t:TurnEvidence) WHERE t.turn_id IN ['a'] RETURN t"))
        assert "Node By Index Scan" in plan
    finally:
        repo.close()
