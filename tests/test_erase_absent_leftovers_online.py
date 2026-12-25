"""Erasing a memory whose node is already gone still cleans the leftovers naming it (both engines).

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``
with the installed indexes built. Both graphs start empty and are thrown away.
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
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import (
    ERASED,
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


def _rel_count(rig: _Rig, uuid: str) -> int:
    rows = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c", params={"u": uuid}
    )
    return int(rows[0]["c"])


def _props(rig: _Rig, uuid: str) -> dict[str, Any] | None:
    rows = rig.repo.execute(
        "MATCH (n) WHERE n.uuid = $u RETURN properties(n) AS p", params={"u": uuid}
    )
    return dict(rows[0]["p"]) if rows else None


def _entity(rig: _Rig, name: str, *, ns: str, gid: str | None = None) -> str:
    uuid = f"{rig.ns}-{name}-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, name: $name, content: $name, "
        "namespace: $ns, group_id: $gid})",
        params={"u": uuid, "name": name, "ns": ns, "gid": ns if gid is None else gid},
    )
    return uuid


def _raw_capture(rig: _Rig, gone: str, *, ns: str, tag: str = "rc") -> str:
    uuid = f"{rig.ns}-{tag}-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, name: $u, content: $u, namespace: $ns, group_id: $ns, "
        "raw_capture_for: $gone, raw_capture: true})",
        params={"u": uuid, "ns": ns, "gone": gone},
    )
    return uuid


def _view(
    rig: _Rig,
    gone: str,
    *,
    ns: str,
    by: str = "episode_uuids",
    retired: bool = False,
    current: bool | None = None,
) -> str:
    prop, value = {
        "episode_uuids": ("episode_uuids", [gone]),
        "turn_evidence_uuid": ("turn_evidence_uuid", gone),
        "view_subject_uuid": ("view_subject_uuid", gone),
    }[by]
    uuid = f"{rig.ns}-view-{uuidlib.uuid4().hex[:6]}"
    current = not retired if current is None else current
    rig.repo.execute(
        "CREATE (v:Entity {uuid: $u, name: $name, summary: $summary, content: $content, "
        "is_view: true, view_kind: 'scalar_state', view_current: $current, qs_current: $current, "
        "retired: $retired, namespace: $ns, group_id: $ns}) "
        f"SET v.{prop} = $value",
        params={
            "u": uuid, "name": f"{uuid} name", "summary": f"{uuid} summary",
            "content": f"{uuid} content", "current": bool(current),
            "retired": bool(retired), "ns": ns, "value": value,
        },
    )
    return uuid


def _note(rig: _Rig, memory_uuid: str, *, ns: str, text: str = "note") -> str:
    uuid = f"{rig.ns}-note-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (n:StaleAnchorVerification {uuid: $u, memory_uuid: $m, namespace: $ns, "
        "path: 'src/leftover.py', outcome: 'still_valid', notes: $text})",
        params={"u": uuid, "m": memory_uuid, "ns": ns, "text": text},
    )
    return uuid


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


def _fact_edge(
    rig: _Rig, edge_uuid: str, *, source: str, target: str, fact: str | None,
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
    rig: _Rig, *, kept_edge: str, cause_edge: str, group_id: str, kept_fact: str, cause_fact: str,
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


def _derived_ids(rig: _Rig, op_id: str) -> set[str]:
    return {
        str(row["subject_value"])
        for row in rig.coord.subjects.fetch_subjects(op_id, subject_type="DERIVED_UUID")
    }


@pytest.mark.online
def test_a_absent_target_erase_removes_raw_capture_edge_and_conflict(rig) -> None:
    gone = f"{rig.ns}-a-gone-{uuidlib.uuid4().hex[:6]}"
    rc = _raw_capture(rig, gone, ns=rig.ns, tag="a-rc")
    other = _entity(rig, "a-other", ns=rig.ns)
    edge = _fact_edge(
        rig, f"{rig.ns}-a-edge", source=rc, target=other, fact="raw capture fact", episodes=[]
    )
    conflict = _conflict(
        rig, kept_edge=edge, cause_edge=f"{rig.ns}-a-missing", group_id=rig.ns,
        kept_fact="raw capture kept fact", cause_fact="raw capture cause fact",
    )
    assert _count(rig, "Entity", "uuid", rc) == 1
    assert _rel_count(rig, edge) == 1
    assert _props(rig, conflict) is not None

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert _count(rig, "Entity", "uuid", rc) == 0
    assert _rel_count(rig, edge) == 0
    assert _props(rig, conflict) is None
    assert rc in _derived_ids(rig, str(outcome["op_id"]))


@pytest.mark.online
def test_a2_absent_target_erase_removes_a_note_on_the_raw_captures_own_uuid(rig) -> None:
    gone = f"{rig.ns}-a2-gone-{uuidlib.uuid4().hex[:6]}"
    rc = _raw_capture(rig, gone, ns=rig.ns, tag="a2-rc")
    note = _note(rig, rc, ns=rig.ns, text="raw capture note")
    assert _count(rig, "Entity", "uuid", rc) == 1
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 1

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert _count(rig, "Entity", "uuid", rc) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0
    assert outcome["derived"]["leftover_notes_deleted"] == 1


@pytest.mark.online
@pytest.mark.parametrize(
    "naming", ["episode_uuids", "turn_evidence_uuid", "view_subject_uuid"]
)
def test_b_absent_target_erase_retires_and_blanks_a_view_naming_it(rig, naming: str) -> None:
    gone = f"{rig.ns}-b-{naming}-{uuidlib.uuid4().hex[:6]}"
    view = _view(rig, gone, ns=rig.ns, by=naming)
    assert _count(rig, "Entity", "uuid", view) == 1

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert outcome["derived"]["leftover_views_scrubbed"] == 1
    props = _props(rig, view)
    assert props is not None
    assert props.get("retired") is True
    assert props.get("view_current") is False
    assert props.get("summary") == ""
    assert props.get("name") == ""
    assert props.get("content") == ""


@pytest.mark.online
def test_b2_absent_target_erase_blanks_a_retired_subject_view_with_an_extra_property(rig) -> None:
    gone = f"{rig.ns}-b2-gone-{uuidlib.uuid4().hex[:6]}"
    view = _view(rig, gone, ns=rig.ns, by="view_subject_uuid", retired=True)
    rig.repo.execute(
        "MATCH (v:Entity {uuid: $u}) SET v.leftover_note_text = 'extra text'",
        params={"u": view},
    )
    before = _props(rig, view)
    assert before is not None
    assert before.get("retired") is True
    assert before.get("view_current") is False
    assert before.get("leftover_note_text") == "extra text"

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert outcome["derived"]["leftover_views_scrubbed"] == 1
    after = _props(rig, view)
    assert after is not None
    assert "leftover_note_text" not in after
    assert after.get("retired") is True
    assert after.get("view_current") is False
    assert after.get("summary") == ""
    assert after.get("name") == ""
    assert after.get("content") == ""


@pytest.mark.online
def test_c_absent_target_erase_removes_a_note_filed_against_the_gone_target(rig) -> None:
    gone = f"{rig.ns}-c-gone-{uuidlib.uuid4().hex[:6]}"
    note = _note(rig, gone, ns=rig.ns, text="target note")
    before = _props(rig, note)
    assert before is not None
    assert before.get("namespace") == rig.ns
    assert "group_id" not in before

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0
    assert outcome["derived"]["leftover_notes_deleted"] == 1


@pytest.mark.online
def test_d_scoped_absent_target_erase_leaves_another_namespace_unchanged(rig) -> None:
    gone = f"{rig.ns}-d-gone-{uuidlib.uuid4().hex[:6]}"
    local = {
        "rc": _raw_capture(rig, gone, ns=rig.ns, tag="d-local-rc"),
        "view": _view(rig, gone, ns=rig.ns, by="view_subject_uuid"),
        "note": _note(rig, gone, ns=rig.ns, text="local note"),
    }
    foreign = {
        "rc": _raw_capture(rig, gone, ns=rig.other, tag="d-foreign-rc"),
        "view": _view(rig, gone, ns=rig.other, by="view_subject_uuid"),
        "note": _note(rig, gone, ns=rig.other, text="foreign note"),
    }
    foreign_before = {kind: _props(rig, uuid) for kind, uuid in foreign.items()}
    assert all(props is not None for props in foreign_before.values())

    outcome = rig.coord.erase_memory(gone, caller_namespace=rig.ns)

    assert outcome["reason"] == ERASED
    assert _count(rig, "Entity", "uuid", local["rc"]) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", local["note"]) == 0
    local_view = _props(rig, local["view"])
    assert local_view is not None
    assert local_view.get("retired") is True
    assert local_view.get("view_current") is False
    assert local_view.get("summary") == ""
    assert local_view.get("name") == ""
    assert outcome["derived"]["leftover_views_scrubbed"] == 1
    assert outcome["derived"]["leftover_notes_deleted"] == 1
    for kind, uuid in foreign.items():
        assert _props(rig, uuid) == foreign_before[kind]


@pytest.mark.online
def test_e_unscoped_absent_target_erase_cleans_leftovers_in_every_namespace(rig) -> None:
    gone = f"{rig.ns}-e-gone-{uuidlib.uuid4().hex[:6]}"
    seeded = []
    for ns in (rig.ns, rig.other):
        seeded.append((
            ns,
            _raw_capture(rig, gone, ns=ns, tag="e-rc"),
            _view(rig, gone, ns=ns, by="view_subject_uuid"),
            _note(rig, gone, ns=ns, text="unscoped note"),
        ))

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert outcome["derived"]["leftover_views_scrubbed"] == 2
    assert outcome["derived"]["leftover_notes_deleted"] == 2
    for _ns, rc, view, note in seeded:
        assert _count(rig, "Entity", "uuid", rc) == 0
        assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0
        props = _props(rig, view)
        assert props is not None
        assert props.get("retired") is True
        assert props.get("view_current") is False
        assert props.get("summary") == ""
        assert props.get("name") == ""
        assert props.get("content") == ""


def _rel_props(rig: _Rig, uuid: str) -> dict[str, Any] | None:
    rows = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN properties(r) AS p",
        params={"u": uuid},
    )
    return dict(rows[0]["p"]) if rows else None


def _assert_view_blanked(rig: _Rig, view: str) -> None:
    props = _props(rig, view)
    assert props is not None
    assert props.get("retired") is True
    assert props.get("view_current") is False
    assert props.get("summary") == ""
    assert props.get("name") == ""
    assert props.get("content") == ""


def _raising_on_query(original: Any, needle: str) -> Any:
    def failing(self: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        if needle in query:
            raise RuntimeError("injected")
        return original(self, query, *args, **kwargs)

    return failing


def _seed_revision(db: Path, node_uuid: str, content: str = "secret") -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("2026-01-01T00:00:00Z", node_uuid, "content", content, content, "test"),
        )


def _revision_values(db: Path, node_uuid: str) -> list[tuple[Any, Any]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchall()


@pytest.mark.online
def test_f_absent_target_erase_leaves_unrelated_leftovers_unchanged(rig) -> None:
    gone = f"{rig.ns}-f-gone-{uuidlib.uuid4().hex[:6]}"
    other = f"{rig.ns}-f-other-{uuidlib.uuid4().hex[:6]}"
    gone_rc = _raw_capture(rig, gone, ns=rig.ns, tag="f-gone-rc")
    gone_view = _view(rig, gone, ns=rig.ns, by="view_subject_uuid")
    gone_note = _note(rig, gone, ns=rig.ns, text="gone note")
    gone_conflict = _conflict(
        rig, kept_edge=f"{rig.ns}-f-gone-kept", cause_edge=f"{rig.ns}-f-gone-cause",
        group_id=rig.ns, kept_fact="gone kept fact", cause_fact="gone cause fact",
        cause_episodes=[gone],
    )
    unrelated = {
        "raw_capture": _raw_capture(rig, other, ns=rig.ns, tag="f-other-rc"),
        "view": _view(rig, other, ns=rig.ns, by="view_subject_uuid"),
        "note": _note(rig, other, ns=rig.ns, text="other note"),
        "conflict": _conflict(
            rig, kept_edge=f"{rig.ns}-f-other-kept", cause_edge=f"{rig.ns}-f-other-cause",
            group_id=rig.ns, kept_fact="other kept fact", cause_fact="other cause fact",
            endpoint_uuids=[other], cause_episodes=[other],
        ),
    }
    before = {kind: _props(rig, uuid) for kind, uuid in unrelated.items()}
    assert all(props is not None for props in before.values())

    outcome = rig.coord.erase_memory(gone)

    assert outcome["reason"] == ERASED
    assert _count(rig, "Entity", "uuid", gone_rc) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", gone_note) == 0
    assert _props(rig, gone_conflict) is None
    _assert_view_blanked(rig, gone_view)
    for kind, uuid in unrelated.items():
        assert _props(rig, uuid) == before[kind], kind


@pytest.mark.online
def test_g_second_absent_target_erase_is_a_no_op_and_preserves_the_view(rig) -> None:
    gone = f"{rig.ns}-g-gone-{uuidlib.uuid4().hex[:6]}"
    rc = _raw_capture(rig, gone, ns=rig.ns, tag="g-rc")
    view = _view(rig, gone, ns=rig.ns, by="view_subject_uuid")
    note = _note(rig, gone, ns=rig.ns, text="g note")

    first = rig.coord.erase_memory(gone)

    assert first["reason"] == ERASED
    assert _count(rig, "Entity", "uuid", rc) == 0
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0
    _assert_view_blanked(rig, view)
    view_after_first = _props(rig, view)

    second = rig.coord.erase_memory(gone)

    assert second["reason"] == NOTHING_TO_ERASE
    assert second["derived"]["leftover_views_scrubbed"] == 0
    assert second["derived"]["leftover_notes_deleted"] == 0
    assert _props(rig, view) == view_after_first


@pytest.mark.online
def test_h_absent_target_erase_removes_a_leftover_typed_assertion(rig) -> None:
    gone = f"{rig.ns}-h-gone-{uuidlib.uuid4().hex[:6]}"
    assertion = f"{rig.ns}-h-assertion-{uuidlib.uuid4().hex[:6]}"
    rig.repo.execute(
        "CREATE (:TypedAssertion {assertion_id: $id, namespace: $ns, group_id: $ns, "
        "subject_uuid: $gone, operation: 'absolute', source_key: $sk})",
        params={"id": assertion, "ns": rig.ns, "gone": gone, "sk": f"{assertion}-src"},
    )
    assert _count(rig, "TypedAssertion", "assertion_id", assertion) == 1

    rig.coord.erase_memory(gone)

    assert _count(rig, "TypedAssertion", "assertion_id", assertion) == 0


@pytest.mark.online
def test_i_absent_target_erase_keeps_a_recreated_node_and_its_edge(rig) -> None:
    gone = f"{rig.ns}-i-gone-{uuidlib.uuid4().hex[:6]}"
    other = _entity(rig, "i-other", ns=rig.ns)
    rig.repo.execute(
        "CREATE (n:Entity {uuid: $u, name: 'recreated', content: 'recreated', "
        "namespace: $ns, group_id: $ns})",
        params={"u": gone, "ns": rig.ns},
    )
    edge = _fact_edge(
        rig, f"{rig.ns}-i-edge", source=gone, target=other, fact="kept fact",
        episodes=["unrelated-episode"],
    )
    node_before = _props(rig, gone)
    edge_before = _rel_props(rig, edge)
    assert node_before is not None and edge_before is not None

    MemoryQueryRepository(rig.repo)._erase_absent_target(
        gone, [gone], None, None, "op-i", None
    )

    assert _props(rig, gone) == node_before
    assert _rel_props(rig, edge) == edge_before


@pytest.mark.online
def test_j_replay_after_a_crash_before_the_edge_statement_cleans_leftovers(
    rig, monkeypatch
) -> None:
    gone = f"{rig.ns}-j-gone-{uuidlib.uuid4().hex[:6]}"
    rc = _raw_capture(rig, gone, ns=rig.ns, tag="j-rc")
    view = _view(rig, gone, ns=rig.ns, by="view_subject_uuid")
    note = _note(rig, gone, ns=rig.ns, text="j note")
    original = MemoryQueryRepository._execute_erasure
    with monkeypatch.context() as patched:
        patched.setattr(
            MemoryQueryRepository,
            "_execute_erasure",
            _raising_on_query(original, "OPTIONAL MATCH (:Entity)-[fe:RELATES_TO]"),
        )
        with pytest.raises(RuntimeError, match="injected"):
            rig.coord.erase_memory(gone)

    assert rig.replay() == "REPLAYED"
    assert _count(rig, "Entity", "uuid", rc) == 0
    _assert_view_blanked(rig, view)
    assert _count(rig, "StaleAnchorVerification", "uuid", note) == 0


@pytest.mark.online
def test_k_absent_target_erase_purges_a_sidecar_row_keyed_by_its_raw_capture(rig) -> None:
    gone = f"{rig.ns}-k-gone-{uuidlib.uuid4().hex[:6]}"
    rc = _raw_capture(rig, gone, ns=rig.ns, tag="k-rc")
    db = rig.journal.db_path
    _seed_revision(db, rc, content="rc secret")
    assert _revision_values(db, rc) == [("rc secret", "rc secret")]

    outcome = rig.coord.erase_memory(gone)

    assert _revision_values(db, rc) == [(None, None)]
    assert outcome["reason"] == GRAPH_ALREADY_ABSENT
