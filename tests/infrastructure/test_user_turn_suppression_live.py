"""A replaced value read from user messages, stored by the real writers, on both engines (#1252, #1672).

Tests that wrote the assertion's source id by hand gave it the uuid of the episode that mentions the
memory. The real writer stores the user turn's id, so those tests passed while production found
nothing. Only the episode Graphiti would have written is seeded here.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain import scalar_view_suppression
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.evidence_projection import project_admitted_turn
from menhir.services.recall_support_frontier import RecallFrontierMixin
from menhir.services.retire_judge import nominate
from menhir.services.typed_scalar_service import TypedScalarPerceptionService

pytestmark = pytest.mark.online

QUESTION = "How many rare coins do I own now?"
OLD, NEW, OTHER = "user owns 20 rare coins", "user owns 37 rare coins", "Dana is a nurse"
#: A memory whose text matches the old value, and only its name says it is about someone else.
PRIYA = "Priya"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    with FalkorLiteRepository(tmp_path / "user-turn-suppression.rdb") as repo:
        yield repo


def _say(adapter: MemoryGraphAdapter, ns: str, text: str, occurred_at: str, memories: list[str]) -> str:
    """One user message: its turn, its projection, and the episode and memories extraction made of it."""
    turn = adapter.record_turn_evidence(
        text=text, role="user", declarant="user", namespace=ns, source_kind="claude_code_hook",
        session_id=ns, occurred_at=occurred_at, prompt_id=uuid4().hex,
    )["turn_id"]
    projection = project_admitted_turn(
        adapter, turn_evidence_uuid=turn, session_id=ns, user_id="u", namespace=ns)
    assert projection.created
    adapter.neo4j.execute(
        """
        MATCH (p:Episodic {uuid: $projection})
        SET p.resolved_episode_uuid = $twin, p.processing_state = 'READY'
        CREATE (e:Episodic {uuid: $twin, group_id: $ns, content: p.content})
        WITH e UNWIND $memories AS name
        CREATE (e)-[:MENTIONS]->(:Entity {uuid: $ns + name, group_id: $ns, name: name,
                                          content: CASE name WHEN 'Priya' THEN 'owns 20 rare coins' ELSE name END})
        """,
        {"projection": projection.queue_uuid, "twin": uuid4().hex, "ns": ns, "memories": memories},
    )
    return str(turn)


def _model(_system: str, _user: str) -> str:
    """Extraction's reply for the page of two messages below."""
    return json.dumps([
        {"episode": i, "observations": [{
            "subject": "user", "attribute": "rare_coins_owned", "scope": "", "value_kind": "count",
            "unit": "", "operation": "absolute", "value": value, "importance": "tracked",
            "stated_span": f"I own {value} rare coins"}]}
        for i, value in enumerate((20, 37))
    ])


@pytest.fixture
def ns(store: Any) -> str:
    """The user said 20 coins, then 37. Values are read from the turns the way consolidation does."""
    ns = "user-turn-" + uuid4().hex
    adapter = MemoryGraphAdapter(neo4j=store)
    turns = [
        _say(adapter, ns, "I own 20 rare coins. Dana is a nurse. Priya owns 20 rare coins.",
             "2026-01-01T00:00:00Z", [OLD, OTHER, PRIYA]),
        _say(adapter, ns, "I own 37 rare coins", "2026-02-01T00:00:00Z", [NEW]),
    ]
    page = adapter.load_next_scalar_batch(ns, perceiver_version="v1")
    assert [row["uuid"] for row in page] == turns
    service = TypedScalarPerceptionService(adapter, adapter.scalar_state_service(), perceiver_version="v1")
    service.ensure_activated()
    outcome = service.perceive_and_persist(
        [SimpleNamespace(uuid=row["uuid"], content=row["content"]) for row in page], _model,
        k=1, threshold=1.0, namespace=ns, canonical_self=True, read_epoch=adapter.read_gate_fence(ns).epoch,
        episode_reference_time={row["uuid"]: str(row["valid_at"]) for row in page}.get,
    )
    assert outcome["bound"] == 2, outcome
    return ns


async def _hidden(store: Any, ns: str, question: str) -> set[str]:
    service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=build_graph_backend(store)))
    memories = [{"uuid": ns + name, "name": name} for name in (OLD, NEW, OTHER)]
    hidden = await RecallFrontierMixin._plan_view_authority_suppression(service, question, ns, memories)
    return {uuid.removeprefix(ns) for uuid in hidden}


def test_the_lookup_finds_the_replaced_value(store: Any, ns: str) -> None:
    rows = build_graph_backend(store).suppressible_provenance(
        namespace=ns, candidate_uuids=[ns + name for name in (OLD, NEW, OTHER)])
    old = next(row for row in rows if row["candidate_uuid"] == ns + OLD)
    assert (old["stale_value"], old["view_value"], old["evidence_tier"]) == ("20", "37", "agent")
    assert all(row["through_user_turn"] is True for row in rows)


@pytest.mark.parametrize("question", [
    QUESTION,
    "Is the number of rare coins I own now the same as last winter?",
    "How many bikes do I currently own?",
])
async def test_recall_still_hides_nothing_learned_from_a_user_message(
    store: Any, ns: str, question: str,
) -> None:
    assert await _hidden(store, ns, question) == set()


async def test_only_the_switch_holds_the_old_memory_back(
    store: Any, ns: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without this the test above would pass on a lookup that finds nothing, as it did before #1252."""
    monkeypatch.setattr(scalar_view_suppression, "HIDE_THROUGH_USER_TURN", True)
    assert await _hidden(store, ns, QUESTION) == {OLD}


def test_retire_lists_only_the_memory_that_states_the_old_value(store: Any, ns: str) -> None:
    """The same message named Dana and Priya, which says nothing about whether those memories are old."""
    found = {c["uuid"].removeprefix(ns): c["signals"]
             for c in nominate(build_graph_backend(store), ns, limit=100)}
    assert "scalar_replaced" in found[OLD]
    assert not any("scalar_replaced" in signals for name, signals in found.items() if name != OLD)


async def test_a_held_back_row_does_not_decide_whom_the_question_is_about(store: Any, ns: str) -> None:
    """Dad's job came from a user message. It must not change what a directly linked value does."""
    question = "Where does dad work now?"
    direct = {"uuid": ns + "direct", "name": "user works at Acme"}
    rows = [
        {"candidate_uuid": uuid, "subject_uuid": subject, "subject_display": display, "through_user_turn": turn,
         "stale_span": f"works at {old}", "attribute": "work_place", "scope": "", "value_kind": "status",
         "unit": "", "view_value": '"Initech"', "view_valid_at": "2026-02-01T00:00:00Z",
         "evidence_tier": "agent", "view_current": True, "is_sole_current": True,
         "stale_value": json.dumps(old), "stale_valid_at": "2026-01-01T00:00:00Z"}
        for uuid, subject, display, old, turn in (
            (direct["uuid"], "s-user", "user", "Acme", False), (ns + "dad", "s-dad", "dad", "Globex", True))
    ]
    memories = [direct, {"uuid": ns + "dad", "name": "dad works at Globex"}]

    async def hidden(found: list[dict[str, Any]]) -> frozenset[str]:
        backend = SimpleNamespace(suppressible_provenance=lambda **_: found)
        service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=backend))
        return await RecallFrontierMixin._plan_view_authority_suppression(service, question, ns, memories)

    assert await hidden(rows) == await hidden(rows[:1]) == {direct["uuid"]}
