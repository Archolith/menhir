"""A target that goes away or changes namespace mid-erase is never reported as erased (#1324).

The change lands between the cascade's namespace read and its delete statement, on both engines.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from menhir.infrastructure.erasure_attempt_guard import ErasureTargetMovedError
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.erasure_coordinator import ERASED
from tests.test_erase_absent_leftovers_online import (  # noqa: F401 - rig is a fixture
    _props,
    _Rig,
    _view,
    rig,
)

pytestmark = pytest.mark.online


def _before_delete(
    monkeypatch: pytest.MonkeyPatch, target: str, change: Callable[[str], None]
) -> list[str]:
    """Change ``target`` after its cascade read its namespace and before its delete.

    Returns the list each cascaded uuid is added to.
    """
    seen: list[str] = []
    real = MemoryQueryRepository._delete_memory_with_scalar_cascade_in_namespace

    def wrapped(self: Any, node_uuid: str, **kwargs: Any) -> Any:
        seen.append(node_uuid)
        if node_uuid == target:
            change(node_uuid)
        return real(self, node_uuid, **kwargs)

    monkeypatch.setattr(
        MemoryQueryRepository, "_delete_memory_with_scalar_cascade_in_namespace", wrapped
    )
    return seen


def _drop(rig: _Rig, uuid: str) -> None:  # noqa: F811
    rig.repo.execute(
        "MATCH (n) WHERE n.uuid = $u OR n.turn_id = $u DETACH DELETE n", params={"u": uuid}
    )


def _move(rig: _Rig, uuid: str) -> None:  # noqa: F811
    rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) SET n.namespace = $ns, n.group_id = $ns",
        params={"u": uuid, "ns": rig.other},
    )


def _held_fences(rig: _Rig) -> list[str]:  # noqa: F811
    rows = rig.repo.execute(
        "MATCH (f:EvidenceNamespaceFence) WHERE size(coalesce(f.erasing_ops, [])) > 0 "
        "RETURN f.namespace_key AS key ORDER BY key"
    )
    return [str(row["key"]) for row in rows]


def test_a_vanished_target_still_has_its_leftovers_cleaned(rig, monkeypatch) -> None:  # noqa: F811
    target = rig.episode("vanishes", ns=rig.ns)
    leftover = _view(rig, target, ns=rig.ns)
    with monkeypatch.context() as patched:
        _before_delete(patched, target, lambda uuid: _drop(rig, uuid))
        outcome = rig.coord.erase_memory(target)

    assert (_props(rig, leftover) or {}).get("summary") == ""
    assert outcome["reason"] == ERASED
    assert rig.row()["state"] == "COMMITTED"
    assert _held_fences(rig) == []


def test_a_moved_target_is_an_error_and_a_retry_erases_it(rig, monkeypatch) -> None:  # noqa: F811
    target = rig.episode("moves", ns=rig.ns)
    with monkeypatch.context() as patched:
        _before_delete(patched, target, lambda uuid: _move(rig, uuid))
        with pytest.raises(ErasureTargetMovedError):
            rig.coord.erase_memory(target)

    assert _props(rig, target) is not None
    row = rig.row()
    assert row["state"] == "PREPARED"
    assert row["last_error"] == "ErasureTargetMovedError"

    assert rig.replay() == "REPLAYED"
    assert _props(rig, target) is None
    assert _held_fences(rig) == []


def test_a_scoped_retry_never_follows_the_target_out_of_its_namespace(rig, monkeypatch) -> None:  # noqa: F811
    target = rig.episode("moves", ns=rig.ns)
    with monkeypatch.context() as patched:
        _before_delete(patched, target, lambda uuid: _move(rig, uuid))
        with pytest.raises(ErasureTargetMovedError):
            rig.coord.erase_memory(target, caller_namespace=rig.ns)

    with pytest.raises(PermissionError):
        rig.replay()
    assert _props(rig, target) is not None
    assert rig.row()["state"] != "COMMITTED"


def test_one_vanished_target_does_not_stop_the_others(rig, monkeypatch) -> None:  # noqa: F811
    episode = rig.episode("stays", ns=rig.ns)
    turn = rig.turn("vanishes", ns=rig.ns)
    rig.repo.execute(
        "MATCH (e:Episodic {uuid: $e}), (t:TurnEvidence {turn_id: $t}) CREATE (e)-[:ADMITTED_ON]->(t)",
        params={"e": episode, "t": turn},
    )
    leftover = _view(rig, turn, ns=rig.ns, by="turn_evidence_uuid")
    with monkeypatch.context() as patched:
        seen = _before_delete(patched, turn, lambda uuid: _drop(rig, uuid))
        outcome = rig.coord.erase_memory(episode)

    assert set(seen) == {episode, turn}
    assert outcome["reason"] == ERASED
    assert _props(rig, episode) is None
    assert (_props(rig, leftover) or {}).get("summary") == ""
    assert _held_fences(rig) == []
