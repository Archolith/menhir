"""Erasing leaves no leftover graph record tied to the erased content (both engines).

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``
with the installed indexes built. Both graphs start empty and are thrown away.
"""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.edge_invalidation import EdgeInvalidationDecision

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graphiti_edge_invalidation import (
    InvalidationGuardState,
    MenhirEdgeInvalidationHook,
    invalidation_guard_state,
    record_kept_conflicts,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.infrastructure.tool_event_repository import ToolEventRepository
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
    ErasureCoordinator,
)
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.ns = f"leftover-{uuidlib.uuid4().hex[:8]}"
        self.other = f"{self.ns}-other"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        db = tmp_path / "leftover.db"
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

    repo = FalkorLiteRepository(tmp_path / "leftover.rdb", database="menhir_leftover_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path)
    finally:
        repo.close(force=True)


def _count(rig: _Rig, label: str, key: str | None = None, value: str | None = None) -> int:
    where = "" if key is None else f" WHERE n.{key} = $value"
    params = {} if key is None else {"value": value}
    rows = rig.repo.execute(f"MATCH (n:{label}){where} RETURN count(n) AS c", params=params)
    return int(rows[0]["c"])


def _entity(rig: _Rig, name: str, *, ns: str, gid: str | None = None) -> str:
    uuid = f"{rig.ns}-{name}-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, name: $name, content: $name, "
        "namespace: $ns, group_id: $gid})",
        params={"u": uuid, "name": name, "ns": ns, "gid": ns if gid is None else gid},
    )
    return uuid


def _check_note(rig: _Rig, memory_uuid: str, *, ns: str, notes: str, path: str) -> str:
    row = ToolEventRepository(rig.repo).record_stale_anchor_verification(
        memory_uuid=memory_uuid, namespace=ns, path=path, outcome="still_valid", notes=notes,
    )
    return str(row["verification"]["uuid"])


def _markers(rig: _Rig, target_id: str) -> list[str]:
    # Shape from typed_assertion_models._record_cypher and reversion_repository._MARK_TURNS
    # (scalar); the 'event:' key is deleted by the purges and has no writer yet.
    rig.repo.execute(
        """
        MERGE (s:TypedReadMarker {marker_key: 'scalar:' + $id})
          ON CREATE SET s.rank = -1, s.turn_id = $id
        SET s.write_at = $now
        MERGE (ev:TypedReadMarker {marker_key: 'event:' + $id})
          ON CREATE SET ev.rank = -1, ev.turn_id = $id
        """,
        params={"id": target_id, "now": "2026-01-01T00:00:00Z"},
    )
    return [f"scalar:{target_id}", f"event:{target_id}"]


def _rebind(rig: _Rig, *, ns: str, tag: str, assertion_id: str) -> str:
    # Shape from typed_assertion_reconciliation.rebind_assertions / rebind_split_assertions.
    rebind_key = f"{rig.ns}-{tag}-op::{assertion_id}"
    rig.repo.execute(
        """
        MERGE (r:AssertionRebind {rebind_key: $key})
          ON CREATE SET r.merge_op_id = $op, r.assertion_id = $aid,
                        r.from_uuid = $from_uuid, r.to_uuid = $to_uuid,
                        r.source_key = $source_key, r.namespace = $ns,
                        r.rebound_at = $now
        """,
        params={
            "key": rebind_key, "op": f"{rig.ns}-{tag}-op", "aid": assertion_id,
            "from_uuid": f"{rig.ns}-{tag}-from", "to_uuid": f"{rig.ns}-{tag}-to",
            "source_key": f"{rig.ns}-{tag}-source", "ns": ns, "now": "2026-01-01T00:00:00Z",
        },
    )
    return rebind_key


def _evidence(
    rig: _Rig, owners: list[str], *, tag: str, artifact_id: str | None = None,
    note: str | None = None,
) -> str:
    # Shape from ArtifactRepository.create_artifact and its FalkorDB twin: evidence keyed on
    # (artifact_id, kind, ref) and linked (owner:Entity)-[:SUPPORTED_BY]->(e:Evidence).
    evidence_uuid = uuidlib.uuid4().hex
    aid = artifact_id or f"{rig.ns}-{tag}-artifact"
    ref = f"src/{tag}-{evidence_uuid[:8]}.py:1"
    rows = rig.repo.execute(
        """
        MERGE (e:Evidence {artifact_id: $aid, kind: 'document', ref: $ref})
          ON CREATE SET e.uuid = $eid, e.directness = 1.0, e.note = $note,
                        e.is_structural = false, e.created_at = $now
        RETURN e.uuid AS uuid
        """,
        params={
            "aid": aid, "ref": ref, "eid": evidence_uuid,
            "note": note or f"{tag} evidence", "now": "2026-01-01T00:00:00Z",
        },
    )
    assert rows and str(rows[0]["uuid"]) == evidence_uuid
    for owner in owners:
        linked = rig.repo.execute(
            "MATCH (o:Entity {uuid: $owner}), (e:Evidence {uuid: $eid}) "
            "MERGE (o)-[:SUPPORTED_BY]->(e) RETURN count(e) AS c",
            params={"owner": owner, "eid": evidence_uuid},
        )
        assert linked and int(linked[0]["c"]) == 1
    return evidence_uuid


def _seed_namespace_records(rig: _Rig, tag: str, *, ns: str) -> dict[str, Any]:
    entity = _entity(rig, f"{tag}-memory", ns=ns)
    note = _check_note(
        rig, entity, ns=ns, notes=f"{tag} note", path=f"src/{tag}.py",
    )
    assertion_id = f"{rig.ns}-{tag}-assertion"
    rebind = _rebind(rig, ns=ns, tag=tag, assertion_id=assertion_id)
    episode = rig.episode(f"{tag}-episode", ns=ns)
    turn = rig.turn(f"{tag}-turn", ns=ns)
    markers = _markers(rig, episode) + _markers(rig, turn)
    evidence = _evidence(rig, [entity], tag=f"{tag}-evidence")
    return {
        "entity": entity, "note": note, "rebind": rebind, "episode": episode,
        "turn": turn, "markers": markers, "evidence": evidence,
    }


def _assert_seeded(rig: _Rig, seeded: dict[str, Any]) -> None:
    assert _count(rig, "StaleAnchorVerification", "uuid", seeded["note"]) == 1
    assert _count(rig, "AssertionRebind", "rebind_key", seeded["rebind"]) == 1
    assert _count(rig, "Evidence", "uuid", seeded["evidence"]) == 1
    for marker_key in seeded["markers"]:
        assert _count(rig, "TypedReadMarker", "marker_key", marker_key) == 1


def _assert_removed(rig: _Rig, seeded: dict[str, Any]) -> None:
    assert _count(rig, "StaleAnchorVerification", "uuid", seeded["note"]) == 0
    assert _count(rig, "AssertionRebind", "rebind_key", seeded["rebind"]) == 0
    assert _count(rig, "Evidence", "uuid", seeded["evidence"]) == 0
    for marker_key in seeded["markers"]:
        assert _count(rig, "TypedReadMarker", "marker_key", marker_key) == 0


@pytest.mark.online
def test_a_namespace_erase_removes_check_notes_rebinds_and_read_markers(rig) -> None:
    seeded = _seed_namespace_records(rig, "a", ns=rig.ns)
    _assert_seeded(rig, seeded)
    preview = rig.adapter.count_namespace_by_label(rig.ns, namespace=rig.ns)
    assert preview == {
        "Entity": 1, "Episodic": 1, "TurnEvidence": 1,
        "StaleAnchorVerification": 1, "AssertionRebind": 1, "Evidence": 1,
    }
    assert rig.adapter.count_namespace(rig.ns, namespace=rig.ns) == sum(preview.values())

    rig.coord.erase_namespace(rig.ns)

    _assert_removed(rig, seeded)
    assert rig.adapter.count_namespace(rig.ns, namespace=rig.ns) == 0


@pytest.mark.online
def test_a_namespace_erase_removes_a_check_note_that_carries_no_namespace(rig) -> None:
    """Notes written before they were stamped are found through their memory."""
    notes = {}
    for ns in (rig.ns, rig.other):
        memory = _entity(rig, "a-unstamped", ns=ns)
        notes[ns] = _check_note(rig, memory, ns=ns, notes="old note", path="src/old.py")
    rig.repo.execute("MATCH (v:StaleAnchorVerification) REMOVE v.namespace")

    rig.coord.erase_namespace(rig.ns)

    assert _count(rig, "StaleAnchorVerification", "uuid", notes[rig.ns]) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", notes[rig.other]) == 1


@pytest.mark.online
def test_c_memory_erase_of_an_entity_removes_its_check_note_and_sole_evidence(rig) -> None:
    entity = _entity(rig, "c-entity", ns=rig.ns)
    note = _check_note(rig, entity, ns=rig.ns, notes="c note", path="src/c.py")
    evidence = _evidence(rig, [entity], tag="c")
    assert _count(rig, "Entity", "uuid", entity) == 1
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 1
    assert _count(rig, "Evidence", "uuid", evidence) == 1

    rig.coord.erase_memory(entity)

    assert _count(rig, "Entity", "uuid", entity) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0
    assert _count(rig, "Evidence", "uuid", evidence) == 0


@pytest.mark.online
def test_d_memory_erase_of_an_episode_removes_its_deleted_derived_entitys_check_note(rig) -> None:
    episode = rig.episode("d-episode", ns=rig.ns)
    derived = _entity(rig, "d-derived", ns=rig.ns)
    rig.repo.execute(
        "MATCH (e:Episodic {uuid: $ep}), (n:Entity {uuid: $ent}) "
        "MERGE (e)-[:MENTIONS]->(n)",
        params={"ep": episode, "ent": derived},
    )
    note = _check_note(rig, derived, ns=rig.ns, notes="derived note", path="src/d.py")
    assert _count(rig, "Entity", "uuid", derived) == 1
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 1

    rig.coord.erase_memory(episode)

    assert _count(rig, "Entity", "uuid", derived) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0


@pytest.mark.online
def test_e_memory_erase_of_an_episode_removes_read_markers_keyed_by_its_uuid(rig) -> None:
    episode = rig.episode("e-episode", ns=rig.ns)
    markers = _markers(rig, episode)
    for marker_key in markers:
        assert _count(rig, "TypedReadMarker", "marker_key", marker_key) == 1

    rig.coord.erase_memory(episode)

    assert _count(rig, "Episodic", "uuid", episode) == 0
    for marker_key in markers:
        assert _count(rig, "TypedReadMarker", "marker_key", marker_key) == 0


@pytest.mark.online
def test_f_memory_erase_keeps_evidence_also_supported_by_an_outside_owner(rig) -> None:
    target = _entity(rig, "f-target", ns=rig.ns)
    outside = _entity(rig, "f-outside", ns=rig.other)
    shared = _evidence(rig, [target, outside], tag="f-shared")
    sole = _evidence(rig, [target], tag="f-sole")
    assert _count(rig, "Entity", "uuid", target) == 1
    assert _count(rig, "Entity", "uuid", outside) == 1
    assert _count(rig, "Evidence", "uuid", shared) == 1
    assert _count(rig, "Evidence", "uuid", sole) == 1

    rig.coord.erase_memory(target)

    assert _count(rig, "Entity", "uuid", target) == 0
    assert _count(rig, "Entity", "uuid", outside) == 1
    assert _count(rig, "Evidence", "uuid", shared) == 1
    assert _count(rig, "Evidence", "uuid", sole) == 0


@pytest.mark.online
def test_f_namespace_erase_keeps_evidence_also_supported_by_an_outside_namespace_owner(
    rig,
) -> None:
    target = _entity(rig, "f-ns-target", ns=rig.ns)
    outside = _entity(rig, "f-ns-outside", ns=rig.other)
    shared = _evidence(rig, [target, outside], tag="f-ns-shared")
    sole = _evidence(rig, [target], tag="f-ns-sole")
    assert _count(rig, "Entity", "uuid", target) == 1
    assert _count(rig, "Entity", "uuid", outside) == 1
    assert _count(rig, "Evidence", "uuid", shared) == 1
    assert _count(rig, "Evidence", "uuid", sole) == 1

    rig.coord.erase_namespace(rig.ns)

    assert _count(rig, "Entity", "uuid", target) == 0
    assert _count(rig, "Entity", "uuid", outside) == 1
    assert _count(rig, "Evidence", "uuid", shared) == 1
    assert _count(rig, "Evidence", "uuid", sole) == 0


@pytest.mark.online
def test_g_memory_erase_leaves_another_namespace_records_untouched(rig) -> None:
    target = _entity(rig, "g-target", ns=rig.ns)
    foreign = _seed_namespace_records(rig, "g-foreign", ns=rig.other)
    assert _count(rig, "Entity", "uuid", target) == 1
    _assert_seeded(rig, foreign)

    rig.coord.erase_memory(target)

    assert _count(rig, "Entity", "uuid", target) == 0
    _assert_seeded(rig, foreign)


@pytest.mark.online
def test_g_namespace_erase_leaves_another_namespace_records_untouched(rig) -> None:
    local = _seed_namespace_records(rig, "g-local", ns=rig.ns)
    foreign = _seed_namespace_records(rig, "g-foreign", ns=rig.other)
    _assert_seeded(rig, local)
    _assert_seeded(rig, foreign)

    rig.coord.erase_namespace(rig.ns)

    _assert_removed(rig, local)
    _assert_seeded(rig, foreign)


@pytest.mark.online
def test_h_a_check_note_after_memory_erase_is_refused(rig) -> None:
    memory = _entity(rig, "h-memory", ns=rig.ns)
    rig.coord.erase_memory(memory)
    assert _count(rig, "Entity", "uuid", memory) == 0

    with pytest.raises(ErasedWriteRefusedError) as refused:
        _check_note(rig, memory, ns=rig.ns, notes="after erase", path="src/h.py")

    assert refused.value.code == "erased"
    assert _count(rig, "StaleAnchorVerification", "memory_uuid", memory) == 0


@pytest.mark.online
def test_h_a_check_note_while_namespace_is_sealed_is_refused(rig, monkeypatch) -> None:
    memory = _entity(rig, "h-sealed", ns=rig.ns)
    rig.crash_before_delete(monkeypatch)
    assert _count(rig, "Entity", "uuid", memory) == 1

    with pytest.raises(ErasedWriteRefusedError):
        _check_note(rig, memory, ns=rig.ns, notes="while sealed", path="src/h.py")

    assert _count(rig, "StaleAnchorVerification", "memory_uuid", memory) == 0


@pytest.mark.online
def test_i_replay_finishes_a_crashed_namespace_erase_and_removes_the_leftovers(
    rig, monkeypatch
) -> None:
    seeded = _seed_namespace_records(rig, "i", ns=rig.ns)
    _assert_seeded(rig, seeded)

    rig.crash_before_delete(monkeypatch)
    _assert_seeded(rig, seeded)

    assert rig.replay() == "REPLAYED"
    _assert_removed(rig, seeded)


@pytest.mark.online
def test_b_memory_erase_of_an_artifact_removes_its_evidence(rig) -> None:
    artifact_id = f"{rig.ns}-artifact-{uuidlib.uuid4().hex[:6]}"
    created = rig.adapter.create_artifact(
        artifact_id=artifact_id,
        artifact_type="PLAN",
        summary="artifact summary",
        source="agent",
        status="candidate",
        evidence=[{"kind": "document", "ref": "src/artifact.py:1",
                   "note": "artifact evidence"}],
    )
    assert created["evidence_count"] == 1
    rows = rig.repo.execute(
        "MATCH (a:Entity {artifact_id: $id}) RETURN a.uuid AS uuid",
        params={"id": artifact_id},
    )
    assert rows
    artifact_uuid = str(rows[0]["uuid"])
    assert _count(rig, "Evidence", "artifact_id", artifact_id) == 1

    rig.coord.erase_memory(artifact_uuid)

    assert _count(rig, "Entity", "artifact_id", artifact_id) == 0
    assert _count(rig, "Evidence", "artifact_id", artifact_id) == 0


# ------------------------------------------------------------------ #895: entity erase conflicts

def _fact_edge(
    rig, edge_uuid: str, *, source: str, target: str, fact: str | None,
    episodes: list[str] | None = None, namespace: str | None = None,
) -> str:
    ns = namespace or rig.ns
    rig.repo.execute(
        "MATCH (s:Entity {uuid: $source}), (t:Entity {uuid: $target}) "
        "CREATE (s)-[:RELATES_TO {uuid: $edge, fact: $fact, episodes: $episodes, "
        "group_id: $ns, namespace: $ns}]->(t)",
        params={"edge": edge_uuid, "source": source, "target": target, "fact": fact,
                "episodes": list(episodes or []), "ns": ns},
    )
    return edge_uuid


def _conflict(
    rig, *, kept_edge: str, cause_edge: str, group_id: str, kept_fact: str, cause_fact: str,
    endpoint_uuids: list[str] | None = None, uuid: str | None = None,
    cause_episodes: list[str] | None = None,
) -> str:
    conflict_uuid = uuid or f"{rig.ns}-c-{uuidlib.uuid4().hex[:8]}"
    query = (
        "CREATE (c:EdgeInvalidationConflict {uuid: $uuid, kept_edge_uuid: $kept, "
        "cause_edge_uuid: $cause, group_id: $group_id, namespace: $group_id, "
        "kept_fact: $kept_fact, cause_fact: $cause_fact, status: 'unresolved', "
        "seen_count: 7, reason: 'contradiction', cause_source: 'user', "
        "cause_episode_uuids: $eps})"
    )
    params: dict[str, Any] = {
        "uuid": conflict_uuid, "kept": kept_edge, "cause": cause_edge, "group_id": group_id,
        "kept_fact": kept_fact, "cause_fact": cause_fact, "eps": list(cause_episodes or []),
    }
    if endpoint_uuids is not None:
        query += " SET c.endpoint_uuids = $endpoints"
        params["endpoints"] = list(endpoint_uuids)
    rig.repo.execute(query, params=params)
    return conflict_uuid


def _props(rig, uuid: str) -> dict[str, Any] | None:
    rows = rig.repo.execute(
        "MATCH (c:EdgeInvalidationConflict {uuid: $u}) RETURN properties(c) AS p",
        params={"u": uuid},
    )
    return dict(rows[0]["p"]) if rows else None


def _fact_rows(rig, text: str) -> int:
    rows = rig.repo.execute(
        "MATCH (c:EdgeInvalidationConflict) WHERE c.kept_fact CONTAINS $t "
        "OR c.cause_fact CONTAINS $t RETURN count(c) AS n", params={"t": text},
    )
    return int(rows[0]["n"]) if rows else 0


class _RepoWriterDriver:
    """record_kept_conflicts over the rig's own repository (real writer statement)."""

    def __init__(self, repo: Any) -> None:
        self.repo = repo
        if dialect_for(repo).native:
            from graphiti_core.driver.driver import GraphProvider

            self.provider = GraphProvider.FALKORDB

    async def execute_query(self, cypher: str, **params: Any) -> list[dict[str, Any]]:
        return self.repo.execute(cypher, params)


class _UnreadableStore:
    async def execute_query(self, *_a: Any, **_k: Any) -> Any:
        raise ConnectionError("stored source unavailable")


def _keep_through_hook(context: Any) -> list[Any]:
    state = InvalidationGuardState(owner="o", source="claude-code")

    async def run() -> None:
        token = invalidation_guard_state.set(state)
        try:
            decision = await MenhirEdgeInvalidationHook(
                _UnreadableStore()
            ).decide_edge_invalidation(context)
        finally:
            invalidation_guard_state.reset(token)
        assert decision is EdgeInvalidationDecision.KEEP

    asyncio.run(run())
    return state.kept


def _write_kept(rig, kept: list[Any], cause_episode_uuid: str | None) -> None:
    async def run() -> None:
        await record_kept_conflicts(
            _RepoWriterDriver(rig.repo), kept, cause_episode_uuid=cause_episode_uuid
        )

    asyncio.run(run())


def _derived_ids(rig, op_id: str) -> set[str]:
    return {
        str(row["subject_value"])
        for row in rig.coord.subjects.fetch_subjects(op_id, subject_type="DERIVED_UUID")
    }


@pytest.mark.online
def test_a_entity_erase_removes_conflict_about_its_dropped_kept_edge(rig) -> None:
    target = _entity(rig, "j-target", ns=rig.ns)
    other = _entity(rig, "j-other", ns=rig.ns)
    dropped = f"{rig.ns}-j-kept-edge"
    _fact_edge(rig, dropped, source=target, target=other, fact="dropped kept fact", episodes=[])
    kept_text, cause_text = f"secret kept {uuidlib.uuid4().hex}", f"secret cause {uuidlib.uuid4().hex}"
    record = _conflict(
        rig, kept_edge=dropped, cause_edge=f"{rig.ns}-j-missing-cause", group_id=rig.ns,
        kept_fact=kept_text, cause_fact=cause_text,
    )
    before = _props(rig, record)
    assert before is not None and "endpoint_uuids" not in before
    assert list(before.get("cause_episode_uuids") or []) == []

    rig.coord.erase_memory(target)

    assert _props(rig, record) is None
    assert _fact_rows(rig, kept_text) == 0 and _fact_rows(rig, cause_text) == 0


@pytest.mark.online
def test_b_entity_erase_removes_conflict_about_its_dropped_cause_edge(rig) -> None:
    target = _entity(rig, "k-target", ns=rig.ns)
    other = _entity(rig, "k-other", ns=rig.ns)
    dropped = f"{rig.ns}-k-cause-edge"
    _fact_edge(rig, dropped, source=other, target=target, fact="dropped cause fact", episodes=[])
    kept_text, cause_text = f"secret kept {uuidlib.uuid4().hex}", f"secret cause {uuidlib.uuid4().hex}"
    record = _conflict(
        rig, kept_edge=f"{rig.ns}-k-missing-kept", cause_edge=dropped, group_id=rig.ns,
        kept_fact=kept_text, cause_fact=cause_text,
    )
    before = _props(rig, record)
    assert before is not None and "endpoint_uuids" not in before
    assert list(before.get("cause_episode_uuids") or []) == []

    rig.coord.erase_memory(target)

    assert _props(rig, record) is None
    assert _fact_rows(rig, kept_text) == 0 and _fact_rows(rig, cause_text) == 0


@pytest.mark.online
def test_c_unsaved_cause_edge_conflict_is_found_by_endpoint_uuid(rig) -> None:
    target = _entity(rig, "l-target", ns=rig.ns)
    left = _entity(rig, "l-left", ns=rig.ns)
    right = _entity(rig, "l-right", ns=rig.ns)
    kept_edge, cause_edge = f"{rig.ns}-l-kept", f"{rig.ns}-l-never-saved"
    _fact_edge(rig, kept_edge, source=left, target=right, fact="kept fact", episodes=[])
    kept_text, cause_text = f"secret kept {uuidlib.uuid4().hex}", f"secret cause {uuidlib.uuid4().hex}"
    context = SimpleNamespace(
        target_edge=SimpleNamespace(
            uuid=kept_edge, source_node_uuid=left, target_node_uuid=right,
            fact=kept_text, group_id=rig.ns,
        ),
        cause_edge=SimpleNamespace(
            uuid=cause_edge, source_node_uuid=target, target_node_uuid=right,
            fact=cause_text, group_id=rig.ns,
        ),
        reason=SimpleNamespace(value="contradiction"), target_is_new=False,
    )
    kept = _keep_through_hook(context)
    assert len(kept) == 1 and set(kept[0].endpoint_uuids) == {left, right, target}
    _write_kept(rig, kept, "unrelated-episode")
    rows = rig.repo.execute(
        "MATCH (c:EdgeInvalidationConflict {kept_edge_uuid: $k, cause_edge_uuid: $c}) "
        "RETURN c.uuid AS u, c.endpoint_uuids AS eps",
        params={"k": kept_edge, "c": cause_edge},
    )
    assert len(rows) == 1 and target in list(rows[0]["eps"])
    record = str(rows[0]["u"])

    rig.coord.erase_memory(target)

    assert _props(rig, record) is None
    assert _fact_rows(rig, kept_text) == 0 and _fact_rows(rig, cause_text) == 0


@pytest.mark.online
def test_d_unrelated_conflicts_survive_entity_erase_unchanged(rig) -> None:
    target = _entity(rig, "m-target", ns=rig.ns)
    a, b = _entity(rig, "m-a", ns=rig.ns), _entity(rig, "m-b", ns=rig.ns)
    c, d = _entity(rig, "m-c", ns=rig.other), _entity(rig, "m-d", ns=rig.other)
    local_k = _fact_edge(rig, f"{rig.ns}-m-lk", source=a, target=b, fact="lk", episodes=[])
    local_c = _fact_edge(rig, f"{rig.ns}-m-lc", source=a, target=b, fact="lc", episodes=[])
    foreign_k = _fact_edge(rig, f"{rig.other}-m-fk", source=c, target=d, fact="fk", episodes=[], namespace=rig.other)
    foreign_c = _fact_edge(rig, f"{rig.other}-m-fc", source=c, target=d, fact="fc", episodes=[], namespace=rig.other)
    local = _conflict(rig, kept_edge=local_k, cause_edge=local_c, group_id=rig.ns,
                      kept_fact="local kept", cause_fact="local cause", endpoint_uuids=[a, b])
    foreign = _conflict(rig, kept_edge=foreign_k, cause_edge=foreign_c, group_id=rig.other,
                        kept_fact="foreign kept", cause_fact="foreign cause", endpoint_uuids=[c, d])
    local_before, foreign_before = _props(rig, local), _props(rig, foreign)

    rig.coord.erase_memory(target)

    assert _props(rig, local) == local_before
    assert _props(rig, foreign) == foreign_before


@pytest.mark.online
def test_e_surviving_fact_clears_ended_by_naming_a_dropped_edge(rig) -> None:
    target = _entity(rig, "n-target", ns=rig.ns)
    other = _entity(rig, "n-other", ns=rig.ns)
    x, y = _entity(rig, "n-x", ns=rig.ns), _entity(rig, "n-y", ns=rig.ns)
    dropped = _fact_edge(rig, f"{rig.ns}-n-dropped", source=target, target=other, fact="gone", episodes=[])
    survivor = _fact_edge(rig, f"{rig.ns}-n-survivor", source=x, target=y, fact="stays", episodes=[])
    rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() SET r.ended_by_reason = 'contradiction', "
        "r.ended_by_episode = $ep, r.ended_by_edge = $dropped",
        params={"u": survivor, "ep": "unrelated-episode", "dropped": dropped},
    )

    rig.coord.erase_memory(target)

    rows = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.fact AS fact, "
        "r.ended_by_reason AS reason, r.ended_by_episode AS ep, r.ended_by_edge AS edge",
        params={"u": survivor},
    )
    assert len(rows) == 1 and rows[0]["fact"] == "stays"
    assert (rows[0].get("reason"), rows[0].get("ep"), rows[0].get("edge")) == (None, None, None)


@pytest.mark.online
def test_f_dropped_edge_uuids_are_recorded_as_derived_subjects(rig) -> None:
    target = _entity(rig, "o-target", ns=rig.ns)
    other = _entity(rig, "o-other", ns=rig.ns)
    dropped = _fact_edge(rig, f"{rig.ns}-o-dropped", source=target, target=other, fact="fat", episodes=[])

    outcome = rig.coord.erase_memory(target)

    assert outcome.get("op_id")
    assert dropped in _derived_ids(rig, str(outcome["op_id"]))


@pytest.mark.online
def test_g_erasing_the_same_entity_twice_does_not_fail(rig) -> None:
    target = _entity(rig, "p-target", ns=rig.ns)
    other = _entity(rig, "p-other", ns=rig.ns)
    dropped = _fact_edge(rig, f"{rig.ns}-p-dropped", source=target, target=other, fact="fat", episodes=[])
    record = _conflict(rig, kept_edge=dropped, cause_edge=f"{rig.ns}-p-missing", group_id=rig.ns,
                       kept_fact="kept", cause_fact="cause")

    first = rig.coord.erase_memory(target)
    second = rig.coord.erase_memory(target)

    assert first["reason"] in {ERASED, ERASED_INCOMPLETE}
    assert second["reason"] in {ERASED, ERASED_INCOMPLETE, GRAPH_ALREADY_ABSENT, NOTHING_TO_ERASE}
    assert _props(rig, record) is None


@pytest.mark.online
def test_h_doomed_entity_erase_removes_its_dropped_edge_conflict(rig) -> None:
    twin = rig.episode("q-twin", ns=rig.ns, gid=rig.ns)
    doomed = _entity(rig, "q-doomed", ns=rig.ns)
    other = _entity(rig, "q-other", ns=rig.ns)
    rig.repo.execute(
        "MATCH (t:Episodic {uuid: $t}), (e:Entity {uuid: $e}) "
        "MERGE (t)-[:MENTIONS {uuid: $m, group_id: $ns}]->(e)",
        params={"t": twin, "e": doomed, "m": f"{rig.ns}-q-mention", "ns": rig.ns},
    )
    dropped = _fact_edge(rig, f"{rig.ns}-q-dropped", source=doomed, target=other, fact=None, episodes=[])
    kept_text = f"doomed secret {uuidlib.uuid4().hex}"
    record = _conflict(rig, kept_edge=dropped, cause_edge=f"{rig.ns}-q-missing", group_id=rig.ns,
                       kept_fact=kept_text, cause_fact="doomed cause")

    outcome = MemoryQueryRepository(rig.repo).delete_memory_with_scalar_cascade(
        twin, operation_id=uuidlib.uuid4().hex, erased_uuids=[twin],
        deletable_entity_uuids=[doomed],
    )

    assert doomed in outcome["derived_entities_deleted_uuids"]
    assert dropped in outcome["derived_edges_deleted_uuids"]
    assert _props(rig, record) is None and _fact_rows(rig, kept_text) == 0
    assert _count(rig, "Entity", "uuid", doomed) == 0


@pytest.mark.online
def test_i_raw_capture_entity_erase_removes_its_dropped_edge_and_conflicts(rig) -> None:
    twin = rig.episode("r-twin", ns=rig.ns, gid=rig.ns)
    rc = _entity(rig, "r-rc", ns=rig.ns)
    other = _entity(rig, "r-other", ns=rig.ns)
    rig.repo.execute("MATCH (e:Entity {uuid: $e}) SET e.raw_capture_for = $t",
                     params={"e": rc, "t": twin})
    dropped = _fact_edge(rig, f"{rig.ns}-r-dropped", source=rc, target=other, fact="kept",
                         episodes=["unrelated-episode"])
    by_edge = _conflict(rig, kept_edge=dropped, cause_edge=f"{rig.ns}-r-missing", group_id=rig.ns,
                        kept_fact="rc kept", cause_fact="rc cause")
    by_endpoint = _conflict(rig, kept_edge=f"{rig.ns}-r-absent-k", cause_edge=f"{rig.ns}-r-absent-c",
                            group_id=rig.ns, kept_fact="rc endpoint kept", cause_fact="rc endpoint cause",
                            endpoint_uuids=[rc, other])

    outcome = MemoryQueryRepository(rig.repo).delete_memory_with_scalar_cascade(
        twin, operation_id=uuidlib.uuid4().hex, erased_uuids=[twin],
        deletable_entity_uuids=[],
    )

    assert rc in outcome["derived_entities_deleted_uuids"]
    assert dropped in outcome["derived_edges_deleted_uuids"]
    assert _props(rig, by_edge) is None and _props(rig, by_endpoint) is None
    assert _count(rig, "Entity", "uuid", rc) == 0


@pytest.mark.online
@pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "unscoped"])
def test_j_absent_target_statement_keeps_the_edges_of_a_recreated_node(rig, scoped: bool) -> None:
    """The existence check and this statement are separate transactions: a node (e.g. a self entity
    with a fixed uuid) can come back in between, and this statement never deletes the node."""
    target, other = _entity(rig, "s-target", ns=rig.ns), _entity(rig, "s-other", ns=rig.ns)
    edge = _fact_edge(rig, f"{rig.ns}-s-new", source=target, target=other, fact="new fact",
                      episodes=["unrelated-episode"])
    repo, dialect = MemoryQueryRepository(rig.repo), dialect_for(rig.repo)
    params: dict[str, Any] = {"node_uuid": target, "erased_uuids": [target], "receipt_op": None}
    if scoped:
        statement = repo._derived_edge_only_scoped_statement(dialect)
        params["namespace_key"] = rig.ns
    else:
        statement = repo._derived_edge_only_statement(dialect)

    rows = rig.repo.execute(statement, params=params)

    assert len(rows) == 1 and list(rows[0]["edges_deleted_uuids"]) == []
    kept = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.fact AS fact", params={"u": edge}
    )
    assert [row["fact"] for row in kept] == ["new fact"]


@pytest.mark.online
def test_k_dropped_edge_without_a_uuid_never_records_an_engine_id(rig) -> None:
    target, other = _entity(rig, "t-target", ns=rig.ns), _entity(rig, "t-other", ns=rig.ns)
    edge = _fact_edge(rig, f"{rig.ns}-t-edge", source=target, target=other, fact="fat", episodes=[])
    engine_id = "id(r)" if dialect_for(rig.repo).native else "elementId(r)"
    rows = rig.repo.execute(
        f"MATCH ()-[r:RELATES_TO {{uuid: $u}}]->() WITH r, {engine_id} AS eid "
        "REMOVE r.uuid RETURN eid", params={"u": edge},
    )
    eid = str(rows[0]["eid"])

    outcome = rig.coord.erase_memory(target)

    assert outcome.get("op_id")
    recorded = _derived_ids(rig, str(outcome["op_id"]))
    assert eid not in recorded and edge not in recorded
    assert _count(rig, "Entity", "uuid", target) == 0
