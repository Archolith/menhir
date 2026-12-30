"""Live: operator split / undo through RuntimeProvider against a real Neo4j.

Online only. Real adapter and temp SQLite journal; a fake embedder records the
embedded text. Preview writes nothing, execute splits, undo restores, and another
silo reads both operations as not_found.
"""

from __future__ import annotations

import uuid as uuidlib
from types import SimpleNamespace

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.domain.session import new_session
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = [pytest.mark.online, pytest.mark.usefixtures("pid_namespace_verifiable")]


class _FakeEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.texts.append(text)
        return [0.11, 0.22, 0.33]


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "entity-split-live.db")


@pytest.fixture
def graph(test_neo4j_repo):
    return MemoryGraphAdapter(neo4j=test_neo4j_repo)


@pytest.fixture
def pair(test_neo4j_repo):
    tag = f"split-op-live-{uuidlib.uuid4().hex[:10]}"
    ids = {
        "o": f"{tag}-o", "p1": f"{tag}-p1", "p2": f"{tag}-p2",
        "e1": f"{tag}-e1", "e2": f"{tag}-e2", "e3": f"{tag}-e3",
        "f1": f"{tag}-f1", "f2": f"{tag}-f2",
    }
    test_neo4j_repo.execute(
        """
        CREATE (o:Entity {uuid:$o, name:'Pemberton Quill', test_tag:$t,
                          namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p1:Entity {uuid:$p1, name:'Aurelia Fenn', test_tag:$t,
                           namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (p2:Entity {uuid:$p2, name:'Caspian Reed', test_tag:$t,
                           namespace:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (e1:Episodic {uuid:$e1, name:'observatory log', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e2:Episodic {uuid:$e2, name:'letter to a friend', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e3:Episodic {uuid:$e3, name:'later note', test_tag:$t,
                             namespace:'default', freshness:'ACTIVE'})
        CREATE (e1)-[:MENTIONS {conf:0.7}]->(o)
        CREATE (e2)-[:MENTIONS {surf:['Pemberton']}]->(o)
        CREATE (e3)-[:MENTIONS]->(o)
        CREATE (e1)-[:RETENTION_SOURCE {direct:true}]->(o)
        CREATE (o)-[:RELATES_TO {uuid:$f1, fact:'Pemberton maps auroras', episodes:[$e1],
                                 weight:0.8}]->(p1)
        CREATE (o)-[:RELATES_TO {uuid:$f2, fact:'Pemberton and Caspian disagree',
                                 episodes:[$e1, $e3]}]->(p2)
        """,
        params={**ids, "t": tag},
    )
    yield {**ids, "tag": tag}
    test_neo4j_repo.execute(
        "MATCH (n) WHERE n.test_tag = $t OR n.uuid = $o OR n.split_from = $o "
        "DETACH DELETE n",
        params={"t": tag, "o": ids["o"]},
    )


@pytest.fixture
def embedder():
    return _FakeEmbedder()


@pytest.fixture
def runtime(graph, journal, embedder, monkeypatch):
    import menhir.infrastructure.graph_operations as go

    monkeypatch.setattr(go, "GraphOperationsJournal", lambda *a, **k: journal)
    built = SimpleNamespace(
        graph_adapter=graph,
        graphiti_client=embedder,
        settings=SimpleNamespace(personal_memory_scalar_history_enabled=False),
    )
    return RuntimeProvider(built, new_session("live"))


def _exists(repo, uuid):
    rows = repo.execute(
        "MATCH (n {uuid: $u}) RETURN count(n) AS c", params={"u": uuid}
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _new_nodes(repo, pair, name):
    rows = repo.execute(
        "MATCH (n:Entity {test_tag: $t}) "
        "WHERE n.name = $name OR n.split_from = $o RETURN count(n) AS c",
        params={"t": pair["tag"], "name": name, "o": pair["o"]},
    )
    return int(rows[0]["c"])


@pytest.mark.asyncio
async def test_preview_writes_nothing(runtime, embedder, pair, journal, test_neo4j_repo):
    result = await runtime.request_entity_split(
        pair["o"], episode_uuids=[pair["e1"], pair["e2"]], new_name="Marlowe Vex",
        namespace="default", execute=False,
    )
    assert result["status"] == "preview", result
    assert embedder.texts == []
    assert _new_nodes(test_neo4j_repo, pair, "Marlowe Vex") == 0
    assert journal.standing_split_rows([pair["o"]]) == []


@pytest.mark.asyncio
async def test_execute_splits_and_undo_with_the_returned_op_id_restores(
    runtime, embedder, pair, journal, test_neo4j_repo
):
    created = await runtime.request_entity_split(
        pair["o"], episode_uuids=[pair["e1"], pair["e2"]], new_name="Marlowe Vex",
        namespace="default", execute=True,
    )
    assert created["status"] == "split", created
    assert embedder.texts == ["Marlowe Vex"]
    assert _exists(test_neo4j_repo, created["new_uuid"])
    assert journal.get(created["op_id"])["state"] == "COMMITTED"

    undone = await runtime.request_entity_split_undo(
        created["op_id"], namespace="default", execute=True,
    )
    assert undone["status"] == "undone", undone
    assert not _exists(test_neo4j_repo, created["new_uuid"])
    assert journal.get(created["op_id"])["state"] == "REVERSED"


@pytest.mark.asyncio
async def test_another_silo_gets_not_found_for_both_ops(
    runtime, embedder, pair, test_neo4j_repo
):
    created = await runtime.request_entity_split(
        pair["o"], episode_uuids=[pair["e1"], pair["e2"]], new_name="Marlowe Vex",
        namespace="default", execute=True,
    )
    assert created["status"] == "split", created
    embedded = list(embedder.texts)

    split_refused = await runtime.request_entity_split(
        pair["o"], episode_uuids=[pair["e1"], pair["e2"]], new_name="Other Name",
        namespace="tenant-b", execute=True,
    )
    undo_refused = await runtime.request_entity_split_undo(
        created["op_id"], namespace="tenant-b", execute=True,
    )
    lookup_refused = await runtime.request_entity_split_undo(
        "", entity_uuid=pair["o"], namespace="tenant-b", execute=True,
    )
    for result in (split_refused, undo_refused, lookup_refused):
        assert result["status"] == "refused" and result["reason"] == "not_found", result
    assert embedder.texts == embedded
    assert _exists(test_neo4j_repo, created["new_uuid"])
