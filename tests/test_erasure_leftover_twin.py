"""#895: erasing by the id of a Graphiti episode that is already gone erases its leftover queue node.

Releases before 0.3.0 erased only the `:Episodic` node they were given. The queue node that
survived still holds the verbatim content and names the gone episode in `resolved_episode_uuid`.
"""

from __future__ import annotations

import sqlite3
import uuid as uuidlib
from contextlib import closing
from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.services.erasure_coordinator import ERASED, NOTHING_TO_ERASE
from tests._erase_grid import ENGINES
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erase_grid_online import _Rig

pytestmark = pytest.mark.online


@pytest.fixture(params=ENGINES)
def store(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path, "neo4j")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "twin.rdb", database="menhir_twin_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path, "falkor")
    finally:
        repo.close(force=True)


def _id() -> str:
    return str(uuidlib.uuid4())


def _queue(store: _Rig, namespace: str, gone: str, **extra: Any) -> str:
    props = {
        "uuid": _id(),
        "namespace": namespace,
        "resolved_episode_uuid": gone,
        "processing_state": "READY",
        "content": "verbatim words",
        **extra,
    }
    store.repo.execute("CREATE (q:Episodic) SET q = $props", params={"props": props})
    return props["uuid"]


def _content(store: _Rig, uuid: str) -> str | None:
    rows = store.repo.execute(
        "MATCH (n) WHERE n.uuid = $uuid RETURN n.content AS content", params={"uuid": uuid}
    )
    return rows[0]["content"] if rows else None


@pytest.mark.parametrize("scoped", [False, True])
def test_leftover_queue_node_is_erased_and_the_repeat_finds_nothing(store, scoped) -> None:
    namespace, gone = f"ns-{_id()}", _id()
    queue = _queue(store, namespace, gone)
    scope = {"caller_namespace": namespace} if scoped else {}

    assert store.coord.erase_memory(gone, **scope)["reason"] == ERASED
    assert _content(store, queue) is None
    assert store.coord.erase_memory(gone, **scope)["reason"] == NOTHING_TO_ERASE


def test_scoped_caller_never_reaches_a_foreign_leftover(store) -> None:
    mine, other, gone = f"ns-{_id()}", f"ns-{_id()}", _id()
    foreign = _queue(store, other, gone)

    out = store.coord.erase_memory(gone, caller_namespace=mine)
    assert out["reason"] != ERASED
    assert _content(store, foreign) == "verbatim words"

    own = _queue(store, mine, gone)
    assert store.coord.erase_memory(gone, caller_namespace=mine)["reason"] == ERASED
    assert _content(store, own) is None
    assert _content(store, foreign) == "verbatim words"


def test_unscoped_erase_leaves_leftovers_that_span_namespaces(store) -> None:
    gone = _id()
    nodes = [_queue(store, f"ns-{_id()}", gone) for _ in range(2)]

    store.coord.erase_memory(gone)

    assert [_content(store, node) for node in nodes] == ["verbatim words"] * 2


def test_empty_tombstone_is_not_a_leftover_but_one_with_content_is(store) -> None:
    namespace, gone = f"ns-{_id()}", _id()
    _queue(store, namespace, gone, processing_substage="deleted_by_user", content="")
    assert store.adapter.episodic_twin_uuids(gone) == []

    kept_words = _queue(store, namespace, gone, processing_substage="deleted_by_user")
    assert store.adapter.episodic_twin_uuids(gone) == [kept_words]


def test_crash_before_the_leftover_is_deleted_is_replayed(store, monkeypatch) -> None:
    gone = _id()
    queue = _queue(store, f"ns-{_id()}", gone)
    real = store.adapter.delete_memory_detailed

    def crash_on_queue(node_uuid: str, **kwargs: Any) -> Any:
        if node_uuid == queue:
            raise RuntimeError("crash before the queue node")
        return real(node_uuid, **kwargs)

    monkeypatch.setattr(store.adapter, "delete_memory_detailed", crash_on_queue)
    with pytest.raises(RuntimeError, match="crash before the queue node"):
        store.coord.erase_memory(gone)
    assert _content(store, queue) == "verbatim words"
    monkeypatch.setattr(store.adapter, "delete_memory_detailed", real)

    with closing(sqlite3.connect(store.db_path)) as conn:
        [(op_id, state)] = conn.execute("SELECT op_id, state FROM graph_operations").fetchall()
    assert state == "PREPARED"
    claim_for_retry(store.journal)
    outcome, _ = store.coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=store.journal.get(op_id)["owner_token"]
    )

    assert outcome == "REPLAYED"
    assert _content(store, queue) is None


def test_gone_approval_episode_never_reaches_a_foreign_leftover(store) -> None:
    namespace, gone, candidate = f"ns-{_id()}", _id(), _id()
    store.repo.execute(
        """
        CREATE (:Entity {uuid: $uuid, namespace: $ns, group_id: $ns, name: 'candidate',
                         candidate_structured: '{}', approval_episode_uuids: [$gone]})
        """,
        params={"uuid": candidate, "ns": namespace, "gone": gone},
    )
    foreign = _queue(store, f"ns-{_id()}", gone)
    assert foreign not in store.adapter.erasure_evidence_uuids(candidate)

    own = _queue(store, namespace, gone)
    found = store.adapter.erasure_evidence_uuids(candidate)
    assert own in found
    assert foreign not in found
