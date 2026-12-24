"""Damaged-request, replay-gap and derived-only erasures on a live graph (both engines).

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``
with the installed indexes built. Both graphs start empty and are thrown away. Each test keeps
its journal and subject store in a temp SQLite sidecar under ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
import uuid as uuidlib
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ErasureCoordinator
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry

BAD_REQUEST = "{not json"
SECRET = "The damaged-request probe's favourite colour is cobalt-4172"


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.ns = f"damaged-{uuidlib.uuid4().hex[:8]}"
        self.other = f"{self.ns}-other"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        db = tmp_path / "damaged.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=db)
        self.subjects = ErasureSubjectStore(db_path=db)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=self.subjects,
        )

    def row(self) -> dict[str, Any]:
        [(op_id,)] = self.journal_ops()
        row = self.journal.get(op_id)
        assert row is not None
        return row

    def journal_ops(self) -> list[tuple[str]]:
        with closing(sqlite3.connect(self.journal.db_path)) as conn:
            return conn.execute("SELECT op_id FROM graph_operations").fetchall()

    def replay_details(self) -> tuple[str, dict[str, Any]]:
        claim_for_retry(self.journal)
        row = self.row()
        return self.coord.replay_prepared_row(row, owner_token=row["owner_token"])

    def sql(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.journal.db_path)) as conn, conn:
            return conn.execute(query, params).fetchall()


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(
        tmp_path / "damaged.rdb", database="menhir_damaged_requests_test"
    )
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path)
    finally:
        repo.close(force=True)


def _count(rig: _Rig, label: str, key: str, value: str) -> int:
    rows = rig.repo.execute(
        f"MATCH (n:{label}) WHERE n.{key} = $value RETURN count(n) AS c",
        params={"value": value},
    )
    return int(rows[0]["c"])


def _recorded_reasons(rig: _Rig, op_id: str) -> list[str]:
    row = rig.journal.get(op_id)
    assert row is not None
    parsed = parse_graph_step_record(row.get("erasure_graph_step"))
    return list(parsed["incomplete_reasons"]) if parsed else []


def _seed_episode(
    rig: _Rig, name: str, *, ns: str | None = None, state: str = "READY",
    content: str = SECRET,
) -> str:
    ns = rig.ns if ns is None else ns
    uuid = f"{rig.ns}-{name}-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (n:Episodic {uuid: $u, name: $u, content: $text, namespace: $ns, "
        "group_id: $ns, processing_state: $state})",
        params={"u": uuid, "text": content, "ns": ns, "state": state},
    )
    return uuid


def _seed_unknown_provenance(rig: _Rig) -> tuple[str, str, str]:
    """A queue/twin pair whose derived entity and fact edge have no provenance."""
    queue = f"{rig.ns}-queue-{uuidlib.uuid4().hex[:6]}"
    twin = f"{rig.ns}-twin-{uuidlib.uuid4().hex[:6]}"
    entity = f"{rig.ns}-entity-{uuidlib.uuid4().hex[:6]}"
    endpoint = f"{rig.ns}-endpoint-{uuidlib.uuid4().hex[:6]}"
    edge = f"{rig.ns}-edge-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        """
        CREATE (t:Episodic {uuid: $twin, namespace: $ns, group_id: $ns, content: $text})
        CREATE (:Episodic {uuid: $queue, namespace: $ns, group_id: $ns,
                           resolved_episode_uuid: $twin, processing_state: 'READY',
                           content: $text})
        CREATE (e1:Entity {uuid: $entity, namespace: $ns, group_id: $ns,
                           name: 'derived probe', summary: $text})
        CREATE (e2:Entity {uuid: $endpoint, namespace: $ns, group_id: $ns,
                           name: 'colour', summary: 'a colour'})
        CREATE (t)-[:MENTIONS]->(e1)
        CREATE (e1)-[:RELATES_TO {uuid: $edge, namespace: $ns, group_id: $ns,
                                  name: 'HAS_FAVOURITE_COLOUR', fact: $text,
                                  episodes: $episodes}]->(e2)
        """,
        params={
            "twin": twin, "queue": queue, "entity": entity, "endpoint": endpoint,
            "edge": edge, "ns": rig.ns, "text": SECRET, "episodes": [],
        },
    )
    return queue, entity, edge


def _crash_before_record(rig: _Rig, monkeypatch: pytest.MonkeyPatch, erase) -> None:
    """Run an erase that dies after its graph delete, before the graph-step record."""
    original = GraphOperationsJournal.record_graph_step_finished
    calls = {"n": 0}

    def fail_once(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected: before record")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(GraphOperationsJournal, "record_graph_step_finished", fail_once)
        with pytest.raises(RuntimeError, match="before record"):
            erase()
    assert calls["n"] == 1


def _crash_before_delete(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, erase, method: str
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected")

    with monkeypatch.context() as patched:
        patched.setattr(rig.adapter, method, fail)
        with pytest.raises(RuntimeError, match="injected"):
            erase()


def _seed_revision(rig: _Rig, node_uuid: str, text: str) -> None:
    with closing(sqlite3.connect(rig.journal.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES ('2026-01-01T00:00:00Z', ?, 'content', ?, ?, 'test')",
            (node_uuid, text, text),
        )
        conn.commit()


def _revision_values(rig: _Rig, node_uuid: str) -> list[Any]:
    rows = rig.sql(
        "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
        (node_uuid,),
    )
    return [value for row in rows for value in row if value is not None]


def _nodes_holding(rig: _Rig, text: str) -> int:
    rows = rig.repo.execute(
        "MATCH (n) WHERE n.content = $text OR n.summary = $text RETURN count(n) AS c",
        params={"text": text},
    )
    return int(rows[0]["c"])


def _quarantine_damaged(rig: _Rig, op_id: str) -> None:
    row = rig.journal.get(op_id)
    assert row is not None and row["state"] == "PREPARED"
    rig.journal.mark_needs_review(
        op_id, owner_token=row["owner_token"], observed_error="injected"
    )
    with closing(sqlite3.connect(rig.journal.db_path)) as conn, conn:
        conn.execute(
            "UPDATE graph_operations SET request_json = ? WHERE op_id = ?",
            (BAD_REQUEST, op_id),
        )
        conn.commit()
    assert rig.journal.get(op_id)["request_json"] == BAD_REQUEST


@pytest.mark.online
def test_a_replay_of_a_crashed_memory_erase_keeps_unknown_provenance(rig, monkeypatch) -> None:
    queue, entity, edge = _seed_unknown_provenance(rig)

    _crash_before_record(rig, monkeypatch, lambda: rig.coord.erase_memory(queue))

    outcome, diag = rig.replay_details()
    op_id = str(rig.row()["op_id"])
    assert outcome == "REPLAYED", diag
    assert "unknown_provenance" in diag.get("incomplete_reasons", []), diag
    assert "unknown_provenance" in _recorded_reasons(rig, op_id)
    assert _count(rig, "Episodic", "uuid", queue) == 0
    assert _count(rig, "Entity", "uuid", entity) == 1
    assert rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c", params={"u": edge}
    )[0]["c"] == 1


@pytest.mark.online
def test_b_replay_of_a_crashed_memory_erase_keeps_unfenced_inflight(rig, monkeypatch) -> None:
    queue = _seed_episode(rig, "unfenced", state="ENRICHING")
    rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) SET n.processing_owner = 'w1'",
        params={"u": queue},
    )

    _crash_before_record(rig, monkeypatch, lambda: rig.coord.erase_memory(queue))

    outcome, diag = rig.replay_details()
    op_id = str(rig.row()["op_id"])
    assert outcome == "REPLAYED", diag
    assert "unfenced_inflight" in diag.get("incomplete_reasons", []), diag
    assert "unfenced_inflight" in _recorded_reasons(rig, op_id)
    # An in-flight episode is kept as an emptied stub so its worker stops; its text is gone.
    [stub] = rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
        "n.processing_substage AS substage, n.processing_owner AS owner, n.content AS content",
        params={"u": queue},
    )
    assert (stub["state"], stub["substage"]) == ("FAILED", "deleted_by_user")
    assert stub["owner"] is None and stub["content"] is None
    assert _nodes_holding(rig, SECRET) == 0


@pytest.mark.online
def test_c_an_erase_of_only_derived_data_reports_erased_and_zero_graph_deleted(rig) -> None:
    gone = f"{rig.ns}-gone-{uuidlib.uuid4().hex[:6]}"
    entity = f"{rig.ns}-e1-{uuidlib.uuid4().hex[:6]}"
    endpoint = f"{rig.ns}-e2-{uuidlib.uuid4().hex[:6]}"
    edge = f"{rig.ns}-edge-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        """
        CREATE (:Entity {uuid: $e1, namespace: $ns, group_id: $ns, name: 's', summary: $text})
        CREATE (:Entity {uuid: $e2, namespace: $ns, group_id: $ns, name: 't', summary: 't'})
        """,
        params={"e1": entity, "e2": endpoint, "ns": rig.ns, "text": SECRET},
    )
    # Seed the fact edge separately so it can carry the already-absent memory's uuid.
    rig.repo.execute(
        "MATCH (a:Entity {uuid: $e1}), (b:Entity {uuid: $e2}) "
        "CREATE (a)-[:RELATES_TO {uuid: $edge, namespace: $ns, group_id: $ns, "
        "name: 'HAS_FAVOURITE_COLOUR', fact: $text, episodes: [$gone]}]->(b)",
        params={"e1": entity, "e2": endpoint, "edge": edge, "ns": rig.ns,
                "text": SECRET, "gone": gone},
    )
    assert _count(rig, "Episodic", "uuid", gone) == 0

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == "erased", outcome
    assert outcome["graph_deleted"] == 0, outcome
    assert outcome["derived"]["edges_deleted"] == 1, outcome
    rows = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c", params={"u": edge}
    )
    assert int(rows[0]["c"]) == 0


@pytest.mark.online
@pytest.mark.parametrize("kind", ["memory", "namespace"])
def test_d_damaged_row_is_finished_by_name_and_text_is_gone(rig, monkeypatch, kind) -> None:
    memory = _seed_episode(rig, f"{kind}-memory")
    _seed_revision(rig, memory, SECRET)
    if kind == "memory":
        _crash_before_delete(
            rig, monkeypatch, lambda: rig.coord.erase_memory(memory), "delete_memory_detailed"
        )
        target_name: dict[str, str] = {"memory": memory}
    else:
        _crash_before_delete(
            rig, monkeypatch, lambda: rig.coord.erase_namespace(rig.ns), "delete_namespace"
        )
        target_name = {"namespace": rig.ns}
    op_id = str(rig.row()["op_id"])
    _quarantine_damaged(rig, op_id)

    result = ops.complete_erasure(
        rig.journal,
        {"EXPLICIT_ERASURE": rig.coord},
        op_id,
        by="alice",
        apply=True,
        include_newer=True,
        **target_name,
    )

    assert rig.journal.get(op_id)["state"] == "COMMITTED", result
    assert _count(rig, "Episodic", "uuid", memory) == 0
    assert _nodes_holding(rig, SECRET) == 0
    assert _revision_values(rig, memory) == []
    if kind == "memory":
        assert result["row_closed"] is True, result
        assert result["incomplete_reasons"] == ["stored_request_damaged"], result
    else:
        assert result["ok"] is True and result["complete"] is True, result


@pytest.mark.online
def test_e_b2_missing_memory_inventory_needs_review_and_finishes_by_name(
    rig, monkeypatch
) -> None:
    memory = _seed_episode(rig, "lost-memory")
    _crash_before_delete(
        rig, monkeypatch, lambda: rig.coord.erase_memory(memory), "delete_memory_detailed"
    )
    op_id = str(rig.row()["op_id"])
    with closing(sqlite3.connect(rig.journal.db_path)) as conn, conn:
        conn.execute("DELETE FROM erasure_subjects WHERE op_id = ?", (op_id,))
        conn.commit()
    _quarantine_damaged(rig, op_id)
    res = ops.complete_erasure(rig.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id,
                               by="alice", apply=True, memory=memory)
    assert res["row_closed"] and res["incomplete_reasons"] == ["stored_request_damaged"]
    assert _count(rig, "Episodic", "uuid", memory) == 0


@pytest.mark.online
def test_e_b3_namespace_missing_inventory_needs_name_and_include_newer(
    rig, monkeypatch
) -> None:
    memory = _seed_episode(rig, "lost-namespace-memory")
    _crash_before_delete(
        rig, monkeypatch, lambda: rig.coord.erase_namespace(rig.ns), "delete_namespace"
    )
    op_id = str(rig.row()["op_id"])
    with closing(sqlite3.connect(rig.journal.db_path)) as conn, conn:
        conn.execute(
            "DELETE FROM erasure_subjects WHERE op_id = ? AND subject_type = 'NAMESPACE'",
            (op_id,),
        )
        conn.commit()
    _quarantine_damaged(rig, op_id)
    refused = ops.complete_erasure(rig.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id,
                                   by="alice", apply=True, namespace=rig.ns)
    assert refused["refused"] and "--include-newer" in refused["reason"]
    res = ops.complete_erasure(rig.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id,
                               by="alice", apply=True, include_newer=True, namespace=rig.ns)
    assert res["row_closed"] and res["incomplete_reasons"] == ["stored_request_damaged"]
    assert _count(rig, "Episodic", "uuid", memory) == 0
