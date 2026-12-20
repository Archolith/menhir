"""#1347: the FalkorDBLite publish undo journal, offline.

The live parity cases are in ``test_publish_rollback_parity_live.py``.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import falkor as fk
from menhir.infrastructure import falkor_publish_undo as undo
from menhir.infrastructure.publish_fence import ClaimFence, PublishFenced


def _node(uuid: str, labels: list[str], **props: Any) -> dict[str, Any]:
    return {"kind": "node", "uuid": uuid, "labels": sorted(labels), "start": None, "end": None,
            "props": {"uuid": uuid, **props}}


def _edge(uuid: str, start: str, end: str, **props: Any) -> dict[str, Any]:
    return {"kind": "edge", "uuid": uuid, "labels": ["RELATES_TO"], "start": start, "end": end,
            "props": {"uuid": uuid, **props}}


def _keyed(*records: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {undo.record_key(record): record for record in records}


def _state(queried: set[str], pre: Any = (), post: Any = (), in_flight: set[str] = frozenset()) -> undo.JournalState:
    state = undo.JournalState(q_uuid="q", twin_uuid="twin")
    state.queried = set(queried)
    state.pre = _keyed(*pre)
    state.post = _keyed(*post)
    state.in_flight = set(in_flight)
    return state


def test_collect_ids_reads_id_shaped_keys_only() -> None:
    params = {
        "q_uuid": "q",
        "nodes": [{"uuid": "a", "name": "not-an-id", "labels": ["Entity"]}],
        "entity_edges": [{"uuid": "e", "source_node_uuid": "a", "target_node_uuid": "b"}],
        "entity_edge_uuids": ["e", "f"],
        "uuids": ["g"],
        "targets": [{"uuid": "p", "position": 0}],
        "content": "uuid",
    }
    assert undo.collect_ids(params, exclude=("q",)) == {"a", "b", "e", "f", "g", "p"}


def test_rollback_deletes_what_the_publish_created_edges_first() -> None:
    state = _state({"twin", "c", "n"})
    current = _keyed(_node("twin", ["Episodic"]), _node("c", ["Entity"]), _edge("n", "a", "c"))
    plan = undo.plan_rollback(state, current)
    assert plan[0][0].endswith(" DELETE x") and "DETACH" not in plan[0][0]
    assert [params["uuid"] for _, params in plan] == ["n", "c", "twin"]
    assert all(cypher.endswith("DETACH DELETE x") for cypher, _ in plan[1:])
    # The twin can be left for the twin cleanup, which also removes what hangs off it.
    kept = undo.plan_rollback(state, current, keep=frozenset({"twin"}))
    assert [params["uuid"] for _, params in kept] == ["n", "c"]


def test_rollback_restores_only_values_the_publish_still_owns() -> None:
    pre = _node("a", ["Entity"], summary="old", name_embedding=[1.0, 0.0], kept="x", seen=1)
    post = _node("a", ["Entity", "Person"], summary="new", name_embedding=[0.0, 1.0], seen=2)
    # Another writer changed ``seen`` after the publish wrote it; that value stays.
    cur = _node("a", ["Entity", "Person"], summary="new", name_embedding=[0.0, 1.0], seen=3)
    [(cypher, params)] = undo.plan_rollback(_state({"a"}, [pre], [post]), _keyed(cur))
    assert cypher.startswith("MATCH (x:`Entity` {uuid: $uuid}) SET ")
    assert "x.`kept` = $p" in cypher
    assert "x.`name_embedding` = vecf32($p" in cypher
    assert "x.`summary` = $p" in cypher
    assert "seen" not in cypher
    assert cypher.endswith("REMOVE x:`Person`")
    assert sorted(v for k, v in params.items() if k.startswith("p") and not isinstance(v, list)) == ["old", "x"]


def test_rollback_restores_an_expired_fact_and_removes_added_keys() -> None:
    pre = _edge("e", "a", "b", fact="Ada lives in Paris", fact_embedding=[1.0, 0.0])
    post = _edge("e", "a", "b", fact="Ada lives in Paris", fact_embedding=[1.0, 0.0],
                 invalid_at="2026-12-20", expired_at="2026-12-20")
    [(cypher, params)] = undo.plan_rollback(_state({"e"}, [pre], [post]), _keyed(post))
    assert cypher == (
        "MATCH (a)-[x:`RELATES_TO` {uuid: $uuid}]->(b) WHERE a.uuid = $start AND b.uuid = $end "
        "REMOVE x.`expired_at`, x.`invalid_at`"
    )
    assert params == {"uuid": "e", "start": "a", "end": "b"}


def test_a_statement_that_never_reported_back_counts_as_the_publishs() -> None:
    pre = _node("a", ["Entity"], summary="old")
    stale_post = _node("a", ["Entity"], summary="old")
    cur = _node("a", ["Entity"], summary="written by the failed statement")
    assert undo.plan_rollback(_state({"a"}, [pre], [stale_post]), _keyed(cur)) == []
    [(cypher, _)] = undo.plan_rollback(_state({"a"}, [pre], [stale_post], {"a"}), _keyed(cur))
    assert "x.`summary`" in cypher


def test_unsafe_property_names_are_refused() -> None:
    pre = _node("a", ["Entity"], **{"bad`key": "old"})
    post = _node("a", ["Entity"], **{"bad`key": "new"})
    with pytest.raises(ValueError, match="unsafe graph identifier"):
        undo.plan_rollback(_state({"a"}, [pre], [post]), _keyed(post))


def test_a_rollback_can_be_rerun_after_a_partial_one() -> None:
    pre = _node("a", ["Entity"], summary="old")
    post = _node("a", ["Entity"], summary="new")
    assert undo.plan_rollback(_state({"a"}, [pre], [post]), _keyed(pre)) == []


def _write_journal(path: Path, *events: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"version": undo.JOURNAL_VERSION, "q_uuid": "q", "twin_uuid": "twin"})]
    lines += [json.dumps(event) for event in events]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_load_journal_ignores_a_torn_last_line_only(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    _write_journal(path, {"queried": ["a"], "pre": {}, "in_flight": ["a"]})
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"post": {"to')
    state = undo.load_journal(path)
    assert state is not None and state.queried == {"a"} and state.in_flight == {"a"}

    path.write_text(path.read_text().replace('{"queried"', '{"queri', 1) + '{"post": {}}\n')
    with pytest.raises(json.JSONDecodeError):
        undo.load_journal(path)


def _fake_store(snapshot: list[dict[str, Any]], committed: int) -> tuple[list[str], Any]:
    seen: list[str] = []

    def query(cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(cypher)
        if cypher == undo.COMMITTED_CYPHER:
            return [{"committed": committed}]
        if cypher == undo.SNAPSHOT_CYPHER:
            return snapshot
        return []

    return seen, query


def _row(record: dict[str, Any]) -> dict[str, Any]:
    return {"kind": record["kind"], "uuid": record["uuid"], "labels": record["labels"],
            "start_uuid": record["start"], "end_uuid": record["end"], "props": record["props"]}


def test_recovery_undoes_an_uncommitted_publish(tmp_path: Path) -> None:
    db = tmp_path / "graph.rdb"
    _write_journal(undo.journal_path(db, "twin"), {"queried": ["twin", "c"], "pre": {}, "in_flight": ["twin"]})
    seen, query = _fake_store(
        [_row(_node("twin", ["Episodic"])), _row(_node("c", ["Entity"]))], committed=0
    )
    cleaned: list[tuple[str, str]] = []
    counts = undo.recover_publish_undo_journals(db, query, lambda q, t: cleaned.append((q, t)))
    assert counts == {"rolled_back": 1, "committed": 0, "statements": 1}
    assert seen[-1] == "MATCH (x:`Entity` {uuid: $uuid}) DETACH DELETE x"
    assert cleaned == [("q", "twin")]
    assert not undo.journal_dir(db).exists()


def test_recovery_leaves_a_committed_publish_alone(tmp_path: Path) -> None:
    db = tmp_path / "graph.rdb"
    _write_journal(undo.journal_path(db, "twin"), {"queried": ["twin"], "pre": {}, "in_flight": []})
    seen, query = _fake_store([_row(_node("twin", ["Episodic"]))], committed=1)
    cleaned: list[tuple[str, str]] = []
    assert undo.recover_publish_undo_journals(db, query, lambda q, t: cleaned.append((q, t)))["committed"] == 1
    assert seen == [undo.COMMITTED_CYPHER] and cleaned == []
    assert not undo.journal_dir(db).exists()


class _Locks:
    @contextlib.asynccontextmanager
    async def hold_async(self, keys: Any) -> Any:
        yield


class _Repo:
    fence_locks = _Locks()

    def __init__(self, path: Path) -> None:
        self.path = path


class _Fence:
    claim = ClaimFence("q", "w", "t", "ns", "twin")


class _Journal:
    instances: list[_Journal] = []

    def __init__(self, query: Any, *, q_uuid: str, twin_uuid: str, path: Path | None) -> None:
        self.rolled_back = 0
        self.discarded = 0
        _Journal.instances.append(self)

    async def rollback(self) -> int:
        self.rolled_back += 1
        return 0

    def discard(self) -> None:
        self.discarded += 1


@pytest.mark.parametrize(
    "error", [None, RuntimeError("statement failed"), PublishFenced("erasing_ops")],
    ids=["success", "failure", "veto"],
)
async def test_every_failed_publish_is_rolled_back_including_vetoes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException | None
) -> None:
    import menhir.infrastructure.publish_fence as pf

    monkeypatch.setattr(pf, "claim_lock_key", lambda repo, claim, error: "ns")
    monkeypatch.setattr(undo, "PublishUndoJournal", _Journal)
    cleaned: list[str] = []
    monkeypatch.setattr(fk, "cleanup_unlinked_twin", lambda repo, *, q_uuid, episode_uuid: cleaned.append(episode_uuid))
    _Journal.instances.clear()
    session_cls = fk._build_shared_falkor_session_class(object, _Repo(tmp_path / "g.rdb"))

    async def body(tx: Any, publish_fence: Any) -> str:
        assert tx.publish_undo is _Journal.instances[0]
        if error is not None:
            raise error
        return "published"

    session = session_cls()
    if error is None:
        assert await session.execute_write(body, publish_fence=_Fence()) == "published"
    else:
        with pytest.raises(type(error)):
            await session.execute_write(body, publish_fence=_Fence())
    [journal] = _Journal.instances
    assert journal.rolled_back == (0 if error is None else 1)
    assert journal.discarded == 1
    assert cleaned == ([] if error is None else ["twin"])
    assert session.publish_undo is None
