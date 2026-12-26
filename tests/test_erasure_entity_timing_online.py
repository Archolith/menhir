"""Online timing tests: a derived entity/fact discovered late or shared during an erase."""

from __future__ import annotations

import contextlib
import sqlite3
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from menhir.infrastructure.erasure_late_locks import LateEntityLockedError
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import parse_graph_step_record
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_coordinator
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    ERASURE_KIND,
    ErasureCoordinator,
)
from tests.erasure_retry_claim import claim_for_retry

pytestmark = [pytest.mark.online]

SECRET = "the derived-cleanup probe's favourite colour is teal-9921"
OTHER_OP = "op-other-holder"


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "entity-timing.rdb")
        try:
            yield repo
        finally:
            repo.close()


def _coordinator(repo, tmp_path: Path):
    adapter = MemoryGraphAdapter(neo4j=repo)
    db = tmp_path / "entity-timing.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return adapter, coord, db


def _ids(tag: str) -> dict[str, str]:
    return {
        "tag": tag,
        "ns": f"{tag}-ns",
        "queue": f"{tag}-queue",
        "twin": f"{tag}-twin",
        "entity": f"{tag}-entity",
        "peer": f"{tag}-peer",
        "edge": f"{tag}-edge",
        "other": f"{tag}-other",
        "mention": f"{tag}-mention",
    }


def _seed(repo, ids: dict[str, str]) -> None:
    """Queue node Q, twin T, entity E mentioned only by T, fact E->E2 carried only by T."""
    repo.execute(
        """
        CREATE (t:Episodic {uuid:$twin, group_id:$ns, content:$text, test_tag:$tag})
        CREATE (:Episodic {uuid:$queue, namespace:$ns, resolved_episode_uuid:$twin,
                           processing_state:'READY', content:$text, test_tag:$tag})
        CREATE (e1:Entity {uuid:$entity, name:'derived probe', group_id:$ns,
                           summary:$text, test_tag:$tag})
        CREATE (e2:Entity {uuid:$peer, name:'teal-9921', group_id:$ns, summary:'a colour',
                           test_tag:$tag})
        CREATE (t)-[:MENTIONS {uuid:$mention, group_id:$ns}]->(e1)
        CREATE (e1)-[:RELATES_TO {uuid:$edge, name:'HAS_FAVOURITE_COLOUR', fact:$text,
                                  episodes:[$twin], group_id:$ns, test_tag:$tag}]->(e2)
        """,
        params={**ids, "text": SECRET},
    )


def _other_twin(repo, ids: dict[str, str]) -> None:
    """A second live episode in the same namespace."""
    repo.execute(
        "CREATE (:Episodic {uuid:$other, group_id:$ns, content:'another memory', "
        "test_tag:$tag})",
        params=ids,
    )


def _other_mentions(repo, ids: dict[str, str]) -> None:
    """The live other episode starts mentioning the entity (a second source for it)."""
    repo.execute(
        "MATCH (o:Episodic {uuid:$other}), (e:Entity {uuid:$entity}) "
        "CREATE (o)-[:MENTIONS {uuid:$m, group_id:$ns}]->(e)",
        params={**ids, "m": f"{ids['tag']}-mention2"},
    )


def _cleanup(repo, tag: str) -> None:
    repo.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _exists(repo, node_uuid: str) -> bool:
    rows = repo.execute(
        "MATCH (n) WHERE n.uuid = $u RETURN count(n) AS c", params={"u": node_uuid}
    )
    return int(rows[0]["c"]) > 0


def _edge(repo, edge_uuid: str) -> dict | None:
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid:$u}]->() RETURN r.episodes AS episodes",
        params={"u": edge_uuid},
    )
    return dict(rows[0]) if rows else None


def _sql(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def _exec(db: Path, sql: str, params: tuple = ()) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(sql, params)


def _denylist(db: Path) -> set[str]:
    return {str(v) for (v,) in _sql(db, "SELECT subject_value FROM erased_subject_denylist")}


def _op_row(db: Path, op_id: str) -> tuple[str, str | None]:
    [(state, last_error)] = _sql(
        db, "SELECT state, last_error FROM graph_operations WHERE op_id = ?", (op_id,)
    )
    return str(state), last_error


def _sealed_epoch(db: Path, op_id: str) -> int:
    [(raw,)] = _sql(
        db, "SELECT erasure_graph_step FROM graph_operations WHERE op_id = ?", (op_id,)
    )
    record = parse_graph_step_record(raw)
    assert record is not None
    bounds = record["bounds"]
    assert isinstance(bounds, dict)
    return int(bounds["sealed_epoch"])


def _fence_epoch(adapter: MemoryGraphAdapter, namespace: str) -> int:
    """The epoch a history writer reads from the graph now."""
    return dict(adapter.namespace_erasure_epochs())[namespace]


def _erase_op_id(db: Path) -> str:
    [(op_id,)] = _sql(
        db,
        "SELECT op_id FROM graph_operations WHERE operation_kind = ?",
        (ERASURE_KIND,),
    )
    return str(op_id)


def _replay(coord: ErasureCoordinator, db: Path, op_id: str):
    claim_for_retry(coord.journal)
    row = coord.journal.get(op_id)
    return coord.replay_prepared_row(row, owner_token=row["owner_token"])


def _other_op_locks(db: Path, *, op_id: str, state: str, entity: str) -> None:
    """Insert another operation's journal row and its lock on ``entity``."""
    _exec(
        db,
        "INSERT INTO graph_operations "
        "(op_id, operation_kind, request_json, state, created_at, updated_at) "
        "VALUES (?, 'MERGE', '{}', ?, 't0', 't0')",
        (op_id, state),
    )
    _exec(
        db,
        "INSERT INTO graph_operation_locks "
        "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, 'MERGE', 't0')",
        (entity, op_id),
    )


def _lock_rows(db: Path, entity: str) -> list[tuple]:
    return _sql(
        db,
        "SELECT op_id, operation_kind FROM graph_operation_locks WHERE entity_uuid = ?",
        (entity,),
    )


def _stale_first_preview(adapter, monkeypatch: pytest.MonkeyPatch, entity: str) -> None:
    """The PREPARE preview misses ``entity``; every later preview names it."""
    real_preview = adapter.erasure_derived_preview
    calls = {"n": 0}

    def preview(erased_uuids, *, twin_found=None):
        calls["n"] += 1
        out = dict(real_preview(erased_uuids, twin_found=twin_found))
        if calls["n"] == 1:
            out["entities_delete"] = [
                u for u in out["entities_delete"] if u != entity
            ]
        return out

    monkeypatch.setattr(adapter, "erasure_derived_preview", preview)


def _history_writer(db: Path, subject: str, read_epoch: int) -> bool:
    return McpTelemetryStore(db_path=db).record_memory_revision_unless_erased(
        node_uuid=subject,
        field="content",
        old_value="before",
        new_value="after",
        changed_by="ingest",
        read_epoch=read_epoch,
    )


def _id() -> str:
    return uuidlib.uuid4().hex[:10]


# ---------------------------------------------------------------- previewed then shared
def test_previewed_entity_shared_before_the_delete_survives_and_keeps_history(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-entity-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        real_delete = adapter.delete_memory_detailed
        state = {"shared": False}

        def share_before_delete(node_uuid, **kwargs):
            if not state["shared"]:
                state["shared"] = True
                _other_twin(repo, ids)
                _other_mentions(repo, ids)
            return real_delete(node_uuid, **kwargs)

        monkeypatch.setattr(adapter, "delete_memory_detailed", share_before_delete)

        preview = adapter.erasure_derived_preview([ids["queue"], ids["twin"]])
        assert preview["entities_delete"] == [ids["entity"]]

        outcome = coord.erase_memory(ids["queue"])

        assert outcome["reason"] == ERASED, outcome
        assert _exists(repo, ids["entity"]) is True, "the shared entity was deleted"
        assert ids["entity"] not in _denylist(db), "the surviving entity was denylisted"
        assert _denylist(db) == {ids["queue"], ids["twin"], ids["edge"]}
        epoch = _sealed_epoch(db, outcome["op_id"])
        assert epoch >= 1
        # Finishing the erase moves the fence on: text read while it ran stays refused.
        assert _history_writer(db, ids["entity"], epoch) is False
        current = _fence_epoch(adapter, ids["ns"])
        assert current > epoch
        assert _history_writer(db, ids["entity"], current) is True
    finally:
        _cleanup(repo, tag)


def test_previewed_fact_shared_before_the_delete_survives_and_keeps_history(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-fact-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        real_delete = adapter.delete_memory_detailed
        state = {"shared": False}

        def share_before_delete(node_uuid, **kwargs):
            if not state["shared"]:
                state["shared"] = True
                _other_twin(repo, ids)
                repo.execute(
                    "MATCH ()-[r:RELATES_TO {uuid:$edge}]->() "
                    "SET r.episodes = [$twin, $other]",
                    params=ids,
                )
            return real_delete(node_uuid, **kwargs)

        monkeypatch.setattr(adapter, "delete_memory_detailed", share_before_delete)

        preview = adapter.erasure_derived_preview([ids["queue"], ids["twin"]])
        assert preview["edges_delete"] == [ids["edge"]]

        outcome = coord.erase_memory(ids["queue"])

        assert outcome["reason"] == ERASED, outcome
        edge = _edge(repo, ids["edge"])
        assert edge is not None, "the shared fact edge was deleted"
        assert list(edge["episodes"]) == [ids["other"]]
        assert ids["edge"] not in _denylist(db), "the surviving fact was denylisted"
        # The fact another memory still supports also keeps the entity it belongs to.
        assert _exists(repo, ids["entity"]) is True
        assert _denylist(db) == {ids["queue"], ids["twin"]}
        epoch = _sealed_epoch(db, outcome["op_id"])
        assert epoch >= 1
        # Finishing the erase moves the fence on: text read while it ran stays refused.
        assert _history_writer(db, ids["edge"], epoch) is False
        current = _fence_epoch(adapter, ids["ns"])
        assert current > epoch
        assert _history_writer(db, ids["edge"], current) is True
    finally:
        _cleanup(repo, tag)


# ---------------------------------------------------------------- crashes and replay
def test_crash_after_the_delete_before_checkpoint_replay_denylists_only_deleted(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-crash-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        real_delete = adapter.delete_memory_detailed
        state = {"crashed": False}

        def crash_after_twin_delete(node_uuid, **kwargs):
            result = real_delete(node_uuid, **kwargs)
            # The first real delete: its cascade committed, nothing is checkpointed yet.
            if not state["crashed"]:
                state["crashed"] = True
                raise RuntimeError("injected crash after twin delete")
            return result

        monkeypatch.setattr(adapter, "delete_memory_detailed", crash_after_twin_delete)

        with pytest.raises(RuntimeError, match="injected crash after twin delete"):
            coord.erase_memory(ids["queue"])

        op_id = _erase_op_id(db)
        assert _op_row(db, op_id)[0] == "PREPARED"
        assert _denylist(db) == {ids["queue"], ids["twin"]}

        outcome, _diag = _replay(coord, db, op_id)

        assert outcome == "REPLAYED"
        assert _op_row(db, op_id)[0] == "COMMITTED"
        assert _denylist(db) == {ids["queue"], ids["twin"], ids["entity"], ids["edge"]}
        assert _exists(repo, ids["entity"]) is False
        assert _edge(repo, ids["edge"]) is None
        assert _exists(repo, ids["peer"]) is True
    finally:
        _cleanup(repo, tag)


def test_crash_after_the_late_lock_commits_replay_deletes_the_entity(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-late-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        _other_twin(repo, ids)
        _other_mentions(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        real_preview = adapter.erasure_derived_preview
        real_delete = adapter.delete_memory_detailed
        calls = {"preview": 0, "crashed": False}

        def preview(erased_uuids, *, twin_found=None):
            calls["preview"] += 1
            if calls["preview"] == 2:
                # The other source goes away after PREPARE but before the late claim.
                repo.execute(
                    "MATCH (o:Episodic {uuid:$other}) DETACH DELETE o", params=ids
                )
            return real_preview(erased_uuids, twin_found=twin_found)

        def crash_before_delete(node_uuid, **kwargs):
            if not calls["crashed"]:
                calls["crashed"] = True
                raise RuntimeError("injected delete crash")
            return real_delete(node_uuid, **kwargs)

        monkeypatch.setattr(adapter, "erasure_derived_preview", preview)
        monkeypatch.setattr(adapter, "delete_memory_detailed", crash_before_delete)

        preview_before = adapter.__class__.erasure_derived_preview(
            adapter, [ids["queue"], ids["twin"]]
        )
        assert preview_before["entities_delete"] == []

        with pytest.raises(RuntimeError, match="injected delete crash"):
            coord.erase_memory(ids["queue"])

        op_id = _erase_op_id(db)
        assert _op_row(db, op_id)[0] == "PREPARED"
        assert _exists(repo, ids["queue"]) is True
        assert _exists(repo, ids["entity"]) is True
        assert _lock_rows(db, ids["entity"]) == [(op_id, ERASURE_KIND)]

        outcome, _diag = _replay(coord, db, op_id)

        assert outcome == "REPLAYED"
        assert _op_row(db, op_id)[0] == "COMMITTED"
        assert _exists(repo, ids["entity"]) is False
        assert _denylist(db) == {ids["queue"], ids["twin"], ids["entity"], ids["edge"]}
    finally:
        _cleanup(repo, tag)


# ---------------------------------------------------------------- locked by another operation
def test_late_entity_locked_by_a_prepared_merge_refuses_until_that_op_fails(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-prep-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        _stale_first_preview(adapter, monkeypatch, ids["entity"])
        _other_op_locks(db, op_id=OTHER_OP, state="PREPARED", entity=ids["entity"])

        with pytest.raises(LateEntityLockedError):
            coord.erase_memory(ids["queue"])

        op_id = _erase_op_id(db)
        assert op_id != OTHER_OP
        state, last_error = _op_row(db, op_id)
        assert state == "PREPARED"
        assert last_error == "LateEntityLockedError"
        assert _exists(repo, ids["queue"]) is True
        assert _exists(repo, ids["twin"]) is True
        assert _exists(repo, ids["entity"]) is True
        assert _lock_rows(db, ids["entity"]) == [(OTHER_OP, "MERGE")]
        assert _denylist(db) == {ids["queue"], ids["twin"]}

        _exec(
            db,
            "DELETE FROM graph_operation_locks WHERE entity_uuid = ? AND op_id = ?",
            (ids["entity"], OTHER_OP),
        )
        _exec(db, "UPDATE graph_operations SET state = 'FAILED' WHERE op_id = ?", (OTHER_OP,))

        outcome, _diag = _replay(coord, db, op_id)

        assert outcome == "REPLAYED"
        assert _op_row(db, op_id)[0] == "COMMITTED"
        assert _exists(repo, ids["entity"]) is False
        assert ids["entity"] in _denylist(db)
    finally:
        _cleanup(repo, tag)


def test_late_entity_locked_by_a_needs_review_op_is_held_incomplete(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-held-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, db = _coordinator(repo, tmp_path)
        _stale_first_preview(adapter, monkeypatch, ids["entity"])
        _other_op_locks(db, op_id=OTHER_OP, state="NEEDS_REVIEW", entity=ids["entity"])

        outcome = coord.erase_memory(ids["queue"])

        assert outcome["reason"] == ERASED_INCOMPLETE, outcome
        assert "entity_held_by_other_operation" in outcome["incomplete_reasons"]
        assert _exists(repo, ids["entity"]) is True
        assert ids["entity"] not in _denylist(db)
        assert _lock_rows(db, ids["entity"]) == [(OTHER_OP, "MERGE")]
        assert _op_row(db, _erase_op_id(db))[0] == "COMMITTED"
    finally:
        _cleanup(repo, tag)


# ---------------------------------------------------------------- target already gone: no seal
def _release_rows(db: Path, subject: str) -> list[tuple]:
    return _sql(
        db, "SELECT epoch FROM erased_subject_release WHERE subject_value = ?", (subject,)
    )


def _open_fences(repo, ids: dict[str, str]) -> bool:
    rows = repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key:$ns}) "
        "RETURN size(coalesce(f.erasing_ops, [])) AS ops",
        params={"ns": ids["ns"]},
    )
    return all(int(row["ops"]) == 0 for row in rows)


def _erased_once_then_absorbing_a_gone_memory(repo, ids: dict[str, str], coord, gone: str) -> None:
    """The entity survives a normal erase, then holds text of a memory whose node is gone.

    The fact E->E2 is also supported by the gone memory and by the live one.
    """
    _seed(repo, ids)
    _other_twin(repo, ids)
    _other_mentions(repo, ids)
    repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid:$edge}]->() SET r.episodes = [$twin, $other]", params=ids
    )
    assert coord.erase_memory(ids["queue"])["reason"] == ERASED
    repo.execute(
        "MATCH (e:Entity {uuid:$entity}) SET e.absorbed_from = [$gone]",
        params={**ids, "gone": gone},
    )
    repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid:$edge}]->() SET r.episodes = [$gone, $other]",
        params={**ids, "gone": gone},
    )


@pytest.mark.parametrize("scoped", [True, False])
def test_erasing_a_gone_memory_refuses_older_text_and_releases_the_survivors(
    erasure_repo, tmp_path: Path, scoped: bool
) -> None:
    repo = erasure_repo
    tag = f"timing-gone-{_id()}"
    gone = f"{tag}-gone"
    try:
        ids = _ids(tag)
        adapter, coord, db = _coordinator(repo, tmp_path)
        _erased_once_then_absorbing_a_gone_memory(repo, ids, coord, gone)
        before = _fence_epoch(adapter, ids["ns"])
        assert _release_rows(db, ids["entity"]) == [(before,)]
        assert _release_rows(db, ids["edge"]) == [(before,)]

        outcome = coord.erase_memory(gone, caller_namespace=ids["ns"] if scoped else None)

        assert outcome["derived"]["entities_flagged"] == 1, outcome
        assert outcome["derived"]["edges_flagged"] == 1, outcome
        current = _fence_epoch(adapter, ids["ns"])
        assert current > before
        assert _history_writer(db, ids["entity"], before) is False
        assert _history_writer(db, ids["entity"], current) is True
        # Only the caller's namespace can place a fact; without one it stays blocked.
        assert _history_writer(db, ids["edge"], before) is False
        assert _history_writer(db, ids["edge"], current) is scoped
        assert _open_fences(repo, ids)
    finally:
        _cleanup(repo, tag)


def test_a_crash_after_the_epoch_is_raised_is_finished_by_the_replay(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = erasure_repo
    tag = f"timing-gonecrash-{_id()}"
    gone = f"{tag}-gone"
    try:
        ids = _ids(tag)
        adapter, coord, db = _coordinator(repo, tmp_path)
        _erased_once_then_absorbing_a_gone_memory(repo, ids, coord, gone)
        before = _fence_epoch(adapter, ids["ns"])

        def crash(*_args, **_kwargs):
            raise RuntimeError("injected purge crash")

        with monkeypatch.context() as patched:
            patched.setattr(erasure_coordinator, "purge_content", crash)
            with pytest.raises(RuntimeError, match="injected purge crash"):
                coord.erase_memory(gone, caller_namespace=ids["ns"])
        assert _fence_epoch(adapter, ids["ns"]) > before
        assert _open_fences(repo, ids)
        assert _history_writer(db, ids["entity"], before) is False
        [(op_id,)] = _sql(db, "SELECT op_id FROM graph_operations WHERE state = 'PREPARED'")

        assert _replay(coord, db, op_id)[0] == "REPLAYED"

        assert _history_writer(db, ids["entity"], before) is False
        assert _history_writer(db, ids["entity"], _fence_epoch(adapter, ids["ns"])) is True
        assert _open_fences(repo, ids)
    finally:
        _cleanup(repo, tag)


def test_erasing_a_gone_memory_nothing_holds_leaves_the_fence_alone(
    erasure_repo, tmp_path: Path
) -> None:
    repo = erasure_repo
    tag = f"timing-gonenone-{_id()}"
    try:
        ids = _ids(tag)
        _seed(repo, ids)
        adapter, coord, _db = _coordinator(repo, tmp_path)
        coord.erase_memory(ids["queue"])
        before = _fence_epoch(adapter, ids["ns"])

        coord.erase_memory(f"{tag}-gone", caller_namespace=ids["ns"])

        assert _fence_epoch(adapter, ids["ns"]) == before
    finally:
        _cleanup(repo, tag)
