"""Online counterparts of S7, S9 and S10: a re-sent namespace erase and a waiting memory erase.

Both engines.

Real fence, real checked deletes and a per-test SQLite journal, on the rig of
``test_erasure_attempt_replay_online``.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations_namespace_block import NamespaceEraseUnfinishedError
from tests.test_erasure_attempt_replay_online import _Rig, rig  # noqa: F401 - fixture

pytestmark = [pytest.mark.online]


def _fail(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("injected")


def _rows(rig: _Rig) -> list[tuple[str, str]]:  # noqa: F811
    return rig.sql("SELECT op_id, state FROM graph_operations ORDER BY rowid")


def _crashed(rig: _Rig, shape: str) -> str:  # noqa: F811
    """A first erase that fails before its delete, on a journal that may already hold rows."""
    before = {op for (op, _) in _rows(rig)}
    rig.adapter.before_delete = _fail
    with pytest.raises(RuntimeError, match="injected"):
        rig.erase(shape)
    [op_id] = {op for (op, _) in _rows(rig)} - before
    return op_id


@pytest.mark.parametrize("scoped", [False, True])
def test_s10_a_memory_erase_waits_for_the_namespace_erase(rig, scoped) -> None:  # noqa: F811
    op_id = _crashed(rig, "namespace")
    rig.op_id = op_id  # ``listed`` looks for this op
    assert rig.listed()
    scope = rig.ns if scoped else None

    out = rig.coord.erase_memory(rig.target, caller_namespace=scope)

    assert (out["reason"], out["op_id"]) == ("namespace_erase_unfinished", op_id)
    assert rig.exists(rig.target) and _rows(rig) == [(op_id, "PREPARED")]

    assert rig.erase("namespace")["reason"] == "erased"
    assert not rig.exists(rig.target) and not rig.listed()


def test_s10_an_unfinished_memory_erase_waits_for_a_later_namespace_erase(
    rig,  # noqa: F811
) -> None:
    memory = _crashed(rig, "memory")
    namespace = _crashed(rig, "namespace")

    with pytest.raises(NamespaceEraseUnfinishedError) as caught:
        rig.coord.journal.claim_ended_erasure(
            memory, owner_token=oo.new_claim_token(), ignore_delay=True
        )

    assert caught.value.op_id == namespace and rig.exists(rig.target)
    assert rig.erase("namespace")["op_id"] == namespace
    assert rig.journal.claim_ended_erasure(
        memory, owner_token=oo.new_claim_token(), ignore_delay=True
    )
    row = rig.journal.get(memory)
    assert rig.coord.replay_prepared_row(row, owner_token=row["owner_token"])[0] == "REPLAYED"
    assert dict(_rows(rig)) == {memory: "COMMITTED", namespace: "COMMITTED"}
    assert not rig.exists(rig.target)


@pytest.mark.parametrize("when", ["before_delete", "after_delete"])
def test_s7_the_same_erase_again_finishes_the_first_one(rig, when) -> None:  # noqa: F811
    rig.crash("namespace", when)
    assert rig.listed()

    out = rig.erase("namespace")

    assert out["op_id"] == rig.op_id
    # After the delete ran, the replay finds no node left: that reply is one of the no-node ones.
    expected = ["erased"] if when == "before_delete" else [
        "erased", "graph_already_absent", "nothing_to_erase"
    ]
    assert out["reason"] in expected
    assert _rows(rig) == [(rig.op_id, "COMMITTED")]
    assert not rig.listed() and not rig.exists(rig.target)


def test_s9_after_the_record_the_re_send_also_removes_newer_memories(
    rig, monkeypatch  # noqa: F811
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr("menhir.services.erasure_coordinator.purge_content", _fail)
        with pytest.raises(RuntimeError, match="injected"):
            rig.erase("namespace")
    [(rig.op_id, state)] = _rows(rig)
    assert state == "PREPARED" and not rig.listed()
    newer = f"{rig.tag}-newer"
    rig.adapter.create_pending_episode(
        episode_uuid=newer,
        name=f"anchor-{newer}",
        content=f"content of {newer}",
        session_id=f"{rig.tag}-session",
        user_id="replay-user",
        source="claude-code",
        source_confidence=0.5,
        namespace=rig.ns,
    )
    assert rig.exists(newer)

    out = rig.erase("namespace")

    assert out["reason"] == "erased"
    assert out["op_id"] != rig.op_id
    assert _rows(rig) == [(rig.op_id, "COMMITTED"), (out["op_id"], "COMMITTED")]
    assert not rig.exists(rig.target) and not rig.exists(newer)
    assert not rig.listed()
