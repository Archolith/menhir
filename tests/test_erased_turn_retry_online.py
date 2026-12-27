"""A retried turn capture cannot bring erased text back (ADR 0028), both engines.

Every write goes through ``record_turn_evidence`` as the backend factory builds it, and every erase
through the real coordinator. Graphs and graph fixtures are those of the erased-key record tests.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.infrastructure.graph_backend import build_graph_backend
from tests.test_erased_key_records_online import _Rig

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def turns(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "turns.rdb", database="menhir_turns_test")
    try:
        yield _Rig(repo, tmp_path)
    finally:
        repo.close(force=True)


def _record(rig: _Rig, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("text", "I own three lenses")
    return build_graph_backend(rig.repo).turn_evidence().record_turn_evidence(**kwargs)


def _stored(rig: _Rig) -> list[dict[str, Any]]:
    return rig.repo.execute(
        "MATCH (t:TurnEvidence) RETURN t.turn_id AS turn_id, t.text AS text, "
        "t.evidence_generation AS generation ORDER BY t.turn_id"
    )


def _refused(rig: _Rig, **kwargs: Any) -> ErasedWriteRefusedError:
    before = _stored(rig)
    with pytest.raises(ErasedWriteRefusedError) as raised:
        _record(rig, **kwargs)
    assert _stored(rig) == before
    return raised.value


def _assert_erased(rig: _Rig, **kwargs: Any) -> None:
    refusal = _refused(rig, **kwargs)
    assert (refusal.reason, refusal.permanent) == ("retry_key_erased", True)


#: id -> (capture arguments, namespace written, namespace erased); ``{ns}`` is the rig namespace.
CAPTURES: dict[str, tuple[dict[str, str], str | None, str]] = {
    "explicit-key": ({"turn_key": "key-1"}, "{ns}", "{ns}"),
    "prompt-id": ({"prompt_id": "p-1", "session_id": "s"}, "{ns}", "{ns}"),
    "text-derived": ({"session_id": "s", "cwd": "/w"}, "{ns}", "{ns}"),
    "default-namespace": ({"session_id": "s"}, None, "default"),
    "padded-namespace": ({"turn_key": "key-1"}, "  {ns}  ", "{ns}"),
}


@pytest.mark.parametrize("capture", list(CAPTURES))
def test_the_identical_call_after_a_namespace_erase_is_refused_for_good(turns, capture) -> None:
    kwargs, written, erased = CAPTURES[capture]
    kwargs = {**kwargs, "namespace": written and written.format(ns=turns.ns)}
    assert _record(turns, **kwargs)["created"] is True

    assert turns.coord.erase_namespace(erased.format(ns=turns.ns))["reason"] == "erased"
    assert _stored(turns) == []

    _assert_erased(turns, **kwargs)


def test_the_identical_call_after_a_memory_erase_is_refused_for_good(turns) -> None:
    kwargs = {"namespace": turns.ns, "turn_key": "key-1"}
    turn_id = _record(turns, **kwargs)["turn_id"]
    memory = turns.episode("memory", ns=turns.ns, state="PENDING")
    turns.repo.execute(
        "MATCH (e:Episodic {uuid: $u}), (t:TurnEvidence {turn_id: $t}) "
        "CREATE (e)-[:ADMITTED_ON]->(t)",
        {"u": memory, "t": turn_id},
    )

    turns.coord.erase_memory(memory)
    assert _stored(turns) == []

    _assert_erased(turns, **kwargs)


def test_a_running_erase_refuses_a_new_turn_until_it_finishes(turns, monkeypatch) -> None:
    _record(turns, namespace=turns.ns, turn_key="old")
    turns.crash_before_delete(monkeypatch)

    refusal = _refused(turns, namespace=turns.ns, turn_key="new", text="never recorded")
    assert (refusal.reason, refusal.permanent) == ("erasing_ops", False)

    turns.replay()
    assert _record(turns, namespace=turns.ns, turn_key="new")["created"] is True
    _assert_erased(turns, namespace=turns.ns, turn_key="old")


def test_a_marked_turn_is_refused_for_good_and_left_unchanged(turns) -> None:
    kwargs = {"namespace": turns.ns, "turn_key": "key-1"}
    turn_id = _record(turns, **kwargs)["turn_id"]
    turns.repo.execute("CREATE (:ErasureMarker {subject_uuid: $u})", {"u": turn_id})

    refusal = _refused(turns, **kwargs, text="must not replace")
    assert (refusal.reason, refusal.permanent) == ("source_marked", True)


def test_a_duplicate_keeps_the_first_turn_and_its_generation(turns) -> None:
    kwargs = {"namespace": turns.ns, "turn_key": "key-1"}
    first = _record(turns, **kwargs)
    [before] = _stored(turns)
    turns.repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.generation = f.generation + 5",
        {"ns": turns.ns},
    )

    again = _record(turns, **kwargs)

    assert first["created"] is True and again["created"] is False
    assert again["turn_id"] == first["turn_id"]
    assert _stored(turns) == [before]


def test_another_namespace_and_a_new_key_are_still_accepted(turns) -> None:
    _record(turns, namespace=turns.ns, turn_key="key-1")
    turns.coord.erase_namespace(turns.ns)

    assert _record(turns, namespace=turns.other, turn_key="key-1")["created"] is True
    assert _record(turns, namespace=turns.ns, turn_key="key-2")["created"] is True


def test_a_reset_records_no_key_so_the_same_turn_loads_again(turns) -> None:
    kwargs = {"namespace": turns.ns, "turn_key": "key-1"}
    _record(turns, **kwargs)

    assert turns.coord.erase_namespace(turns.ns, reset=True)["reason"] == "erased"

    assert _record(turns, **kwargs)["created"] is True


def test_a_reset_after_an_erase_does_not_lift_the_refusal(turns) -> None:
    kwargs = {"namespace": turns.ns, "turn_key": "key-1"}
    _record(turns, **kwargs)
    turns.coord.erase_namespace(turns.ns)

    turns.coord.erase_namespace(turns.ns, reset=True)

    _assert_erased(turns, **kwargs)
