"""Online counterparts of S7 and S9: the same namespace erase sent again, both engines.

Real fence, real checked deletes and a per-test SQLite journal, on the rig of
``test_erasure_attempt_replay_online``.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_erasure_attempt_replay_online import _Rig, rig  # noqa: F401 - fixture

pytestmark = [pytest.mark.online]


def _fail(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("injected")


def _rows(rig: _Rig) -> list[tuple[str, str]]:  # noqa: F811
    return rig.sql("SELECT op_id, state FROM graph_operations ORDER BY rowid")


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
