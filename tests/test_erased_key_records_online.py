"""Erased-key records on a real graph (ADR 0028 decision 2), both engines.

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``. Both
graphs start empty and are thrown away, so a default-silo erase is safe here.
"""

from __future__ import annotations

import uuid as uuidlib
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.erased_keys import (
    CANDIDATE_KEY,
    INGEST_KEY,
    TURN_KEY,
    candidate_stored_key,
    erased_record_key,
)
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.work_artifact import ArtifactType
from menhir.infrastructure import erased_key_records
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
from menhir.infrastructure.erasure_fence import ErasureFenceRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.evidence_lifecycle_schema import (
    ensure_evidence_lifecycle_schema,
)
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator
from tests.erasure_retry_claim import claim_for_retry


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.ns = f"keys-{uuidlib.uuid4().hex[:8]}"
        self.other = f"{self.ns}-other"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        db = tmp_path / "keys.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=db)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=ErasureSubjectStore(db_path=db),
        )

    def episode(
        self, name: str, *, ns: str | None, gid: str | None = None, key: str | None = "",
        state: str = "DONE",
    ) -> str:
        uuid = f"{self.ns}-{name}"
        self.repo.execute(
            "CREATE (n:Episodic {uuid: $u, name: $u, content: $u, processing_state: $state}) "
            "SET n.namespace = $ns, n.group_id = $gid, n.ingest_key = $key",
            params={
                "u": uuid, "ns": ns, "gid": ns if gid is None else gid, "state": state,
                "key": f"ingest-{uuid}" if key == "" else key,
            },
        )
        return uuid

    def turn(self, name: str, *, ns: str | None, key: str | None = "") -> str:
        turn_id = f"{self.ns}-{name}"
        self.repo.execute(
            "CREATE (n:TurnEvidence {turn_id: $u, text: $u}) "
            "SET n.namespace = $ns, n.turn_key = $key",
            params={"u": turn_id, "ns": ns, "key": f"turn-{turn_id}" if key == "" else key},
        )
        return turn_id

    def stored_keys(self) -> set[str]:
        found = set()
        for label, prop, key_type in (
            ("Episodic", "ingest_key", INGEST_KEY), ("TurnEvidence", "turn_key", TURN_KEY),
        ):
            rows = self.repo.execute(
                f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL RETURN n.{prop} AS k"
            )
            found |= {erased_record_key(key_type, row["k"]) for row in rows}
        return found

    def records(self) -> list[dict[str, Any]]:
        rows = self.repo.execute("MATCH (k:ErasedRetryKey) RETURN properties(k) AS p")
        return [dict(row["p"]) for row in rows]

    def record_keys(self) -> list[str]:
        return sorted(r["record_key"] for r in self.records())

    def row(self) -> dict[str, Any]:
        [(op_id,)] = self.journal_ops()
        row = self.journal.get(op_id)
        assert row is not None
        return row

    def journal_ops(self) -> list[tuple[str]]:
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.journal.db_path)) as conn:
            return conn.execute("SELECT op_id FROM graph_operations").fetchall()

    def replay(self) -> str:
        claim_for_retry(self.journal)
        row = self.row()
        return self.coord.replay_prepared_row(row, owner_token=row["owner_token"])[0]

    def crash_before_delete(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
        def fail(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("injected")

        with monkeypatch.context() as patched:
            patched.setattr(self.adapter, "delete_namespace", fail)
            with pytest.raises(RuntimeError, match="injected"):
                self.coord.erase_namespace(self.ns, **kwargs)


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "keys.rdb", database="menhir_keys_test")
    try:
        yield _Rig(repo, tmp_path)
    finally:
        repo.close(force=True)


@pytest.mark.online
@pytest.mark.parametrize("scope", ["named", "default"])
def test_namespace_records_are_exactly_the_keys_that_disappear(rig, scope) -> None:
    ns = rig.ns if scope == "named" else "default"
    spellings = [ns, f"  {ns} "] if scope == "named" else [None, "", "default", "   "]
    for i, spelling in enumerate(spellings):
        rig.episode(f"e{i}", ns=spelling, gid=ns)
        rig.turn(f"t{i}", ns=spelling)
    rig.episode("group-only", ns=rig.other, gid=ns)
    rig.episode("pending", ns=ns, state="PENDING")
    rig.episode("no-key", ns=ns, key=None)
    rig.turn("no-turn-key", ns=ns, key=None)
    rig.episode("other", ns=rig.other)
    rig.turn("other-turn", ns=rig.other)
    before = rig.stored_keys()

    assert rig.coord.erase_namespace(ns)["reason"] == "erased"

    assert len(rig.stored_keys()) == 2  # the other namespace
    assert rig.record_keys() == sorted(before - rig.stored_keys())
    assert {r["namespace_key"] for r in rig.records()} == {ns}


@pytest.mark.online
def test_memory_records_are_exactly_the_keys_that_disappear(rig) -> None:
    target = rig.episode("target", ns=rig.ns, state="PENDING")
    rig.episode("bystander", ns=rig.ns)
    before = rig.stored_keys()

    rig.coord.erase_memory(target)

    assert rig.record_keys() == sorted(before - rig.stored_keys())
    assert rig.record_keys() == [erased_record_key(INGEST_KEY, f"ingest-{target}")]


@pytest.mark.online
def test_a_failed_record_deletes_nothing_and_a_retry_finishes(rig, monkeypatch) -> None:
    rig.episode("e", ns=rig.ns)
    rig.turn("t", ns=rig.ns)
    before = rig.stored_keys()
    with monkeypatch.context() as patched:
        patched.setattr(erased_key_records, "_MERGE", "RETURN $rows AS r, $op_id AS o, missing(1)")
        with pytest.raises(Exception):  # noqa: B017 - each driver raises its own type
            rig.coord.erase_namespace(rig.ns)
    assert rig.stored_keys() == before and rig.records() == []
    assert rig.row()["state"] == "PREPARED"

    assert rig.replay() == "REPLAYED"
    assert rig.record_keys() == sorted(before)


@pytest.mark.online
def test_every_key_is_recorded_across_batch_boundaries(rig, monkeypatch) -> None:
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    for i in range(5):
        rig.episode(f"e{i}", ns=rig.ns)
        rig.turn(f"t{i}", ns=rig.ns)
    before = rig.stored_keys()

    rig.coord.erase_namespace(rig.ns)

    assert rig.record_keys() == sorted(before) and len(before) == 10


@pytest.mark.online
def test_a_replay_records_nothing_for_an_unlisted_keyed_node(rig, monkeypatch) -> None:
    rig.episode("e", ns=rig.ns)
    rig.crash_before_delete(monkeypatch)
    late = rig.episode("late", ns=rig.ns)

    assert rig.replay() == "DRIFTED"

    assert erased_record_key(INGEST_KEY, f"ingest-{late}") not in rig.record_keys()
    assert erased_record_key(INGEST_KEY, f"ingest-{late}") in rig.stored_keys()
    assert rig.row()["state"] == "NEEDS_REVIEW"


@pytest.mark.online
def test_a_foreign_node_is_refused_before_anything_is_written(rig) -> None:
    mine = rig.episode("mine", ns=rig.ns)
    foreign = rig.episode("foreign", ns=rig.other)
    fence = ErasureFenceRepository(rig.repo)
    fence.seal_namespace("op-foreign", rig.ns, attempt_id="a", owns=lambda: True)

    with pytest.raises(PermissionError):
        fence.record_memory_keys(
            ErasureAttempt("op-foreign", "a"), [mine, foreign], rig.ns
        )

    assert rig.records() == []


@pytest.mark.online
def test_a_reset_records_nothing_and_keeps_earlier_records(rig, monkeypatch) -> None:
    rig.episode("first", ns=rig.ns)
    rig.coord.erase_namespace(rig.ns)
    earlier = rig.record_keys()
    assert len(earlier) == 1

    rig.episode("second", ns=rig.ns)
    assert rig.coord.erase_namespace(rig.ns, reset=True)["reason"] == "erased"
    assert rig.record_keys() == earlier


@pytest.mark.online
def test_a_record_holds_no_stored_key_and_no_export_or_erase_selects_it(rig) -> None:
    text = "remember my passport number"
    rig.turn("legacy", ns=rig.ns, key=text)
    rig.coord.erase_namespace(rig.ns)
    [record] = rig.records()
    assert all(text not in str(value) for value in record.values())
    assert set(record) == {"record_key", "key_type", "namespace_key", "op_id"}

    for namespace in (None, "default", rig.ns):
        exported = rig.adapter._backend.subject_export_nodes(namespace)
        assert all("ErasedRetryKey" not in node["labels"] for node in exported)
        replayed = rig.adapter._backend.replay_semantic_nodes(namespace or "default")
        assert all("ErasedRetryKey" not in node["labels"] for node in replayed)

    rig.coord.erase_namespace(rig.ns)
    rig.coord.erase_namespace("default")
    assert rig.records() == [record]


@pytest.mark.online
def test_recording_works_with_the_lifecycle_schema_installed(rig) -> None:
    ensure_evidence_lifecycle_schema(rig.repo)
    rig.episode("e", ns=rig.ns)
    rig.coord.erase_namespace(rig.ns)
    assert len(rig.records()) == 1


def _write_todo(rig: _Rig) -> dict[str, Any]:
    return rig.adapter.create_todo(
        content="call the bank", code_ref="src/a.py:3", due_date="2027-02-16", namespace=rig.ns
    )


def _write_temporal(rig: _Rig) -> dict[str, Any]:
    return rig.adapter.create_temporal(
        content="passport expires", target_date="2027-02-16", namespace=rig.ns
    )


def _write_candidate(rig: _Rig, cluster_id: str = "c1") -> dict[str, Any]:
    return rig.adapter.create_candidate(
        content="retries the build", source="painscan", cluster_id=cluster_id, label="retries",
        namespace=rig.ns,
    )


def _write_work_artifact(rig: _Rig) -> dict[str, Any]:
    return rig.adapter._work_artifacts.create_artifact(
        artifact_type=ArtifactType.PLAN, title="plan", namespace=rig.ns
    )


WRITERS = {
    "todo": (_write_todo, "Todo"),
    "temporal": (_write_temporal, "Entity"),
    "candidate": (_write_candidate, "Entity"),
    "work_artifact": (_write_work_artifact, "WorkArtifact"),
}


def _count(rig: _Rig, label: str) -> int:
    [row] = rig.repo.execute(f"MATCH (n:{label}) RETURN count(n) AS c")
    return int(row["c"])


@pytest.mark.online
@pytest.mark.parametrize("writer", list(WRITERS))
def test_a_write_waits_for_an_open_erase_and_succeeds_after_it(rig, writer) -> None:
    write, label = WRITERS[writer]
    fence = ErasureFenceRepository(rig.repo)
    fence.seal_namespace("op-open", rig.ns, attempt_id="a", owns=lambda: True)

    with pytest.raises(ErasedWriteRefusedError) as refused:
        write(rig)
    assert refused.value.code == "erase_in_progress"
    assert _count(rig, label) == 0

    fence.release_attempt("op-open", "a")
    write(rig)
    assert _count(rig, label) == 1


@pytest.mark.online
@pytest.mark.parametrize("target", ["namespace", "memory"])
def test_an_erased_candidate_is_refused_until_it_has_a_new_cluster_id(rig, target) -> None:
    uuid = _write_candidate(rig)["uuid"]
    # A merge or enrichment can rewrite ``source``; the recorded key must not follow it.
    rig.repo.execute(
        "MATCH (n:Entity {uuid: $u}) SET n.source = 'merged'", params={"u": uuid}
    )

    if target == "namespace":
        assert rig.coord.erase_namespace(rig.ns)["reason"] == "erased"
    else:
        rig.coord.erase_memory(uuid)
    assert _count(rig, "Entity") == 0
    assert rig.record_keys() == [
        erased_record_key(CANDIDATE_KEY, candidate_stored_key(rig.ns, "painscan", "c1"))
    ]

    with pytest.raises(ErasedWriteRefusedError) as refused:
        _write_candidate(rig)
    assert refused.value.code == "erased" and refused.value.permanent
    assert _count(rig, "Entity") == 0
    assert _write_candidate(rig, "c2")["created"]


@pytest.mark.online
def test_a_todo_citing_an_erased_memory_is_refused_and_an_uncited_one_is_not(rig) -> None:
    episode = rig.episode("cited", ns=rig.ns)
    rig.coord.erase_memory(episode)

    with pytest.raises(ErasedWriteRefusedError) as refused:
        rig.adapter.create_todo(content="follow up", episode_uuid=episode, namespace=rig.ns)
    assert refused.value.code == "erased"
    assert _count(rig, "Todo") == 0

    _write_todo(rig)
    assert _count(rig, "Todo") == 1
