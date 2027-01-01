"""Copies of an erased memory that no queue node links are found and erased (#883).

The sweep used to look only for one unlinked copy newer than the last attempt, and only while the
erased queue node was still there. Both engines; the graphs start empty and are thrown away.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.services.erasure_compensation import sweep_erased_twin_compensations
from tests.test_erasure_leftover_copies_online import _ago, _Rig, rig  # noqa: F401

pytestmark = [pytest.mark.online]


def _queue(rig: _Rig, uuid: str, name: str, *, state: str = "READY", **props: Any) -> None:  # noqa: F811
    rig.repo.execute(
        "CREATE (n:Episodic {uuid: $u, namespace: $ns, group_id: $ns, name: $name, content: '', "
        "processing_state: $state}) SET n += $props",
        params={"u": uuid, "ns": rig.ns, "name": name, "state": state, "props": props},
    )


def _marker(rig: _Rig, *, op: str = "op-1", key: str | None = None, hours: int = 2) -> None:  # noqa: F811
    rig.repo.execute(
        "CREATE (:ErasureMarker {namespace_key: $key, subject_uuid: $u, op_id: $op, "
        f"sealed_at: {rig.time.format('$at')}}})",
        params={"key": key or rig.ns, "u": rig.queue, "op": op, "at": _ago(hours)},
    )


def _drop_queue(rig: _Rig) -> None:  # noqa: F811
    rig.repo.execute("MATCH (n:Episodic {uuid: $u}) DETACH DELETE n", params={"u": rig.queue})


def _set(rig: _Rig, uuid: str, assignment: str, **params: Any) -> None:  # noqa: F811
    rig.repo.execute(f"MATCH (n:Episodic {{uuid: $u}}) SET {assignment}", params={"u": uuid, **params})


def _age_markers(rig: _Rig) -> None:  # noqa: F811
    rig.repo.execute(
        f"MATCH (m:ErasureMarker {{subject_uuid: $u}}) SET m.sealed_at = {rig.time.format('$at')}",
        params={"u": rig.queue, "at": _ago(2)},
    )


def _marked(rig: _Rig, limit: int = 50) -> int:  # noqa: F811
    return rig.adapter.mark_old_erasure_copies(limit)


def _sweep_twice(rig: _Rig) -> None:  # noqa: F811
    for _ in range(2):
        assert rig.sweep()["errors"] == 0


@pytest.mark.parametrize("checked", [None, "ambiguous", "link_conflict"])
def test_several_unlinked_copies_are_all_erased(rig: _Rig, checked: str | None) -> None:  # noqa: F811
    rig.seed_queue()
    copies = [rig.seed_copy() for _ in range(3)]
    # Written by an attempt before the last one, which the old search skipped.
    _set(rig, copies[0], f"n.created_at = {rig.time.format('$at')}", at=_ago(9))
    if checked:
        rig.adapter.mark_compensation_checked(rig.queue, checked)

    _sweep_twice(rig)

    assert rig.left() == 0
    assert _marked(rig) == 0


def test_startup_on_an_older_graph_still_lets_the_sweep_erase_the_copies(rig: _Rig) -> None:  # noqa: F811
    """The whole startup schema step, not only the backfill the rig can run (#1823)."""
    rig.seed_queue()
    copies = [rig.seed_copy() for _ in range(2)]

    result = rig.adapter.bootstrap_phase_one()
    assert result.success, result.failures
    states = rig.repo.execute(
        "MATCH (n:Episodic) WHERE n.uuid IN $copies RETURN n.processing_state AS state",
        params={"copies": copies},
    )
    assert [row["state"] for row in states] == ["READY", "READY"]

    _sweep_twice(rig)

    assert rig.left() == 0
    assert _marked(rig) == 0


def test_second_copy_goes_while_the_first_is_linked(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue()
    assert rig.adapter.link_erased_twin(rig.queue, rig.seed_copy())
    rig.seed_copy()

    # No marker from the first erase here, so the hour counts from the one this sweep writes.
    assert rig.sweep()["errors"] == 0
    assert rig.left() == 2
    _age_markers(rig)
    _sweep_twice(rig)

    assert rig.left() == 0


def test_the_first_erase_marker_still_counts_after_the_linked_copy_goes(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue()
    _marker(rig)
    assert rig.adapter.link_erased_twin(rig.queue, rig.seed_copy())
    rig.seed_copy()

    _sweep_twice(rig)

    assert rig.left() == 0


class _RefusesOne:
    """A coordinator whose erase of one copy never finishes."""

    def __init__(self, rig: _Rig, refused: str) -> None:  # noqa: F811
        self._rig = rig
        self._refused = refused

    def erase_memory(self, uuid: str, *, include_owner: bool = True) -> dict:
        if uuid == self._refused:
            return {"reason": "namespace_erase_unfinished"}
        return self._rig.coord.erase_memory(uuid, include_owner=include_owner)


@pytest.mark.parametrize("stuck", [0, 1])
def test_a_copy_that_cannot_be_erased_does_not_block_the_next(rig: _Rig, stuck: int) -> None:  # noqa: F811
    _marker(rig)
    copies = sorted(rig.seed_copy() for _ in range(2))
    assert _marked(rig) == 2
    refusing = _RefusesOne(rig, copies[stuck])

    for _ in range(3):
        sweep_erased_twin_compensations(
            rig.adapter, limit=1, coordinator_factory=lambda _: refusing
        )

    assert [row["uuid"] for row in rig.adapter.list_erasure_leftovers(10)] == [copies[stuck]]
    assert rig.left() == 2  # the refused copy and its entity


def test_copy_left_after_a_real_erase_removed_the_queue_node(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue(erased=False)
    linked = rig.seed_copy()
    _set(rig, rig.queue, "n.resolved_episode_uuid = $copy", copy=linked)
    rig.seed_copy()
    assert rig.coord.erase_memory(rig.queue)["reason"] == "erased"
    gone = rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS c", params={"u": rig.queue}
    )
    assert int(gone[0]["c"]) == 0
    assert rig.left() == 2
    assert _marked(rig) == 0  # erased less than an hour ago: a worker may still be writing

    _age_markers(rig)
    _sweep_twice(rig)

    assert rig.left() == 0


def test_two_markers_for_one_memory_mark_its_copy_once(rig: _Rig) -> None:  # noqa: F811
    copy = rig.seed_copy()
    _marker(rig, op="op-1")
    _marker(rig, op="op-2")
    assert _marked(rig) == 1
    assert rig.adapter.list_erasure_leftovers(10) == [{"uuid": copy, "queue_uuid": rig.queue}]


def test_unprovable_copies_do_not_use_up_the_limit(rig: _Rig) -> None:  # noqa: F811
    mine = rig.name
    for _ in range(3):
        rig.name = f"episode-session-{uuidlib.uuid4()}"
        rig.seed_copy()
    rig.name = mine
    rig.seed_queue()
    copy = rig.seed_copy()

    assert _marked(rig, limit=1) == 1
    assert [row["uuid"] for row in rig.adapter.list_erasure_leftovers(10)] == [copy]


def test_copies_a_live_namesake_may_own_do_not_use_up_the_limit(rig: _Rig) -> None:  # noqa: F811
    for _ in range(3):
        rig.queue = str(uuidlib.uuid4())
        rig.name = f"episode-session-{rig.queue}"
        rig.seed_queue()
        rig.seed_copy()
        _queue(rig, str(uuidlib.uuid4()), rig.name)
    rig.queue = str(uuidlib.uuid4())
    rig.name = f"episode-session-{rig.queue}"
    rig.seed_queue()
    # Highest id, so the batches meet the three unprovable copies first.
    copy = rig.seed_copy()
    _set(rig, copy, "n.uuid = $new", new="ffffffff-ffff-4fff-bfff-ffffffffffff")

    assert _marked(rig, limit=2) == 1
    marked = [row["uuid"] for row in rig.adapter.list_erasure_leftovers(10)]
    assert marked == ["ffffffff-ffff-4fff-bfff-ffffffffffff"]


def test_live_memory_with_an_erase_marker_keeps_its_copy(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue(erased=False)
    rig.seed_copy()
    _marker(rig)
    assert _marked(rig) == 0


@pytest.mark.parametrize("state", ["PENDING", "ENRICHING", "READY", "FAILED"])
def test_live_memory_with_the_same_name_keeps_its_copy(rig: _Rig, state: str) -> None:  # noqa: F811
    rig.seed_queue()
    rig.seed_copy()
    _queue(rig, str(uuidlib.uuid4()), rig.name, state=state)
    assert _marked(rig) == 0


def test_copy_linked_by_another_memory_is_kept(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue()
    copy = rig.seed_copy()
    _queue(rig, str(uuidlib.uuid4()), "another name", resolved_episode_uuid=copy)
    assert _marked(rig) == 0


@pytest.mark.parametrize("name", ["episode-{}x", "note-{}", "episode-session{}", "episode-session"])
def test_copy_without_the_memory_id_in_its_name_is_kept(rig: _Rig, name: str) -> None:  # noqa: F811
    rig.name = name.format(rig.queue)
    rig.seed_queue()
    rig.seed_copy()
    assert _marked(rig) == 0


@pytest.mark.parametrize("proof", ["queue node", "marker"])
def test_copy_in_another_namespace_is_kept(rig: _Rig, proof: str) -> None:  # noqa: F811
    if proof == "marker":
        _marker(rig, key="elsewhere")
    else:
        rig.seed_queue()
        _set(rig, rig.queue, "n.namespace = 'elsewhere', n.group_id = 'elsewhere'")
    rig.seed_copy()
    assert _marked(rig) == 0


@pytest.mark.parametrize("proof", ["queue node", "marker"])
def test_recent_erase_is_left_to_its_worker(rig: _Rig, proof: str) -> None:  # noqa: F811
    if proof == "marker":
        _marker(rig, hours=0)
    else:
        rig.seed_queue()
        _set(rig, rig.queue, f"n.erased_at = {rig.time.format('$at')}", at=_ago(0))
    rig.seed_copy()
    assert _marked(rig) == 0


@pytest.mark.parametrize("proof", ["queue node", "marker"])
@pytest.mark.parametrize("copy_group", [None, "", "default"])
def test_default_namespace_spellings_match(
    rig: _Rig, proof: str, copy_group: str | None  # noqa: F811
) -> None:
    if proof == "marker":
        _marker(rig, key="default")
    else:
        rig.seed_queue()
        _set(rig, rig.queue, "n.namespace = 'default', n.group_id = ''")
    copy = rig.seed_copy()
    _set(rig, copy, "n.group_id = $g", g=copy_group)
    assert _marked(rig) == 1


def test_fact_shared_with_a_live_memory_survives(rig: _Rig) -> None:  # noqa: F811
    rig.seed_queue()
    copies = [rig.seed_copy(), rig.seed_copy()]
    live = str(uuidlib.uuid4())
    rig.repo.execute(
        """
        CREATE (l:Episodic {uuid: $live, group_id: $ns, namespace: $ns, name: 'live',
                            content: 'kept', processing_state: 'READY'})
        CREATE (a:Entity {uuid: $a, group_id: $ns, name: 'a', summary: ''})
        CREATE (b:Entity {uuid: $b, group_id: $ns, name: 'b', summary: ''})
        CREATE (l)-[:MENTIONS {uuid: $m1, group_id: $ns}]->(a)
        CREATE (l)-[:MENTIONS {uuid: $m2, group_id: $ns}]->(b)
        CREATE (a)-[:RELATES_TO {uuid: $fact, group_id: $ns, name: 'KNOWS', fact: 'a knows b',
                                 episodes: $sources}]->(b)
        """,
        params={
            "live": live, "ns": rig.ns, "a": f"{live}-a", "b": f"{live}-b", "m1": f"{live}-m1",
            "m2": f"{live}-m2", "fact": f"{live}-fact", "sources": [live, *copies],
        },
    )

    _sweep_twice(rig)

    assert rig.left() == 0
    rows = rig.repo.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.episodes AS episodes",
        params={"u": f"{live}-fact"},
    )
    assert [row["episodes"] for row in rows] == [[live]]


def test_canary_text_is_what_the_rig_seeds(rig: _Rig) -> None:  # noqa: F811
    """``left`` counting zero means erased only if the rig really stores the text."""
    rig.seed_copy()
    assert rig.left() == 2
