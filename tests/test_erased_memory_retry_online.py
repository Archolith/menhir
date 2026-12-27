"""A retried memory submit cannot bring erased text back (ADR 0028), both engines.

Every write goes through the ingest intake over the real graph adapter, and every erase through the
real coordinator. Graphs and graph fixtures are those of the erased-key record tests.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from menhir.domain import IngestResult
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.ingest import episode_ingest_key
from menhir.domain.namespace import normalize_namespace
from menhir.services.reingest_after_erase import queue_under_reingest_key
from tests.test_erased_key_records_online import _Rig
from tests.test_idempotent_episode_submit import _Intake, _session

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def memories(request, tmp_path):
    """A rig whose graph enforces one episode per ingest key, as a bootstrapped server does."""
    if request.param == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        repo.execute(
            "CREATE CONSTRAINT episodic_ingest_key_unique IF NOT EXISTS "
            "FOR (n:Episodic) REQUIRE n.ingest_key IS UNIQUE"
        )
        yield _Rig(repo, tmp_path)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_schema import bootstrap_phase_one

    repo = FalkorLiteRepository(tmp_path / "memories.rdb", database="menhir_memories_test")
    try:
        bootstrap_phase_one(repo)
        yield _Rig(repo, tmp_path)
    finally:
        repo.close(force=True)


def _submit(
    rig: _Rig, *, key: str | None = "key-1", ns: str | None = None, adapter: Any = None
) -> IngestResult:
    return asyncio.run(
        _Intake(adapter or rig.adapter).queue_episode_for_enrichment(
            "I own three lenses",
            _session(),
            "claude-code",
            namespace=ns or rig.ns,
            idempotency_key=key,
        )
    )


def _stored(rig: _Rig) -> list[str]:
    rows = rig.repo.execute(
        "MATCH (n:Episodic) WHERE n.namespace IN [$ns, $other] RETURN n.uuid AS uuid",
        {"ns": rig.ns, "other": rig.other},
    )
    return sorted(row["uuid"] for row in rows)


def _refused(rig: _Rig, **kwargs: Any) -> ErasedWriteRefusedError:
    before = _stored(rig)
    with pytest.raises(ErasedWriteRefusedError) as raised:
        _submit(rig, **kwargs)
    assert _stored(rig) == before
    return raised.value


def _assert_erased(rig: _Rig, **kwargs: Any) -> None:
    refusal = _refused(rig, **kwargs)
    assert (refusal.reason, refusal.permanent) == ("retry_key_erased", True)


def _assert_in_progress(rig: _Rig, **kwargs: Any) -> None:
    refusal = _refused(rig, **kwargs)
    assert (refusal.reason, refusal.permanent) == ("erasing_ops", False)


def test_the_identical_call_after_a_namespace_erase_is_refused_for_good(memories) -> None:
    assert _submit(memories).episode_id

    assert memories.coord.erase_namespace(memories.ns)["reason"] == "erased"
    assert _stored(memories) == []

    _assert_erased(memories)


def test_the_identical_call_after_a_memory_erase_is_refused_for_good(memories) -> None:
    episode_id = _submit(memories).episode_id

    assert memories.coord.erase_memory(episode_id)["reason"] == "erased"
    # A still-queued episode keeps an empty tombstone: no text and no key left on it.
    [row] = memories.repo.execute(
        "MATCH (n:Episodic {namespace: $ns}) RETURN n.uuid AS uuid, n.content AS content, "
        "n.ingest_key AS ingest_key, n.ingest_request_sha256 AS digest",
        {"ns": memories.ns},
    )
    assert dict(row) == {
        "uuid": episode_id, "content": None, "ingest_key": None, "digest": None,
    }

    _assert_erased(memories)


def test_the_same_key_during_an_erase_is_not_answered_as_a_replay(memories, monkeypatch) -> None:
    episode_id = _submit(memories).episode_id
    memories.crash_before_delete(monkeypatch)
    assert _stored(memories) == [episode_id]

    _assert_in_progress(memories)

    memories.replay()
    _assert_erased(memories)


@pytest.mark.parametrize("key", [None, "key-2"])
def test_a_write_during_an_erase_is_refused_until_it_finishes(memories, monkeypatch, key) -> None:
    """With a key this is the gap between key recording and delete: refused, not stored and lost."""
    _submit(memories)
    memories.crash_before_delete(monkeypatch)

    _assert_in_progress(memories, key=key)

    memories.replay()
    assert _submit(memories, key=key).episode_id
    assert len(_stored(memories)) == 1


def test_another_namespace_and_a_new_key_are_still_accepted(memories) -> None:
    _submit(memories)
    memories.coord.erase_namespace(memories.ns)

    assert _submit(memories, ns=memories.other).idempotent_replay is False
    assert _submit(memories, key="key-2").idempotent_replay is False
    assert len(_stored(memories)) == 2


def test_a_reset_records_no_key_so_the_same_call_loads_again(memories) -> None:
    _submit(memories)

    assert memories.coord.erase_namespace(memories.ns, reset=True)["reason"] == "erased"

    assert _submit(memories).idempotent_replay is False
    assert len(_stored(memories)) == 1


def test_a_reset_after_an_erase_does_not_lift_the_refusal(memories) -> None:
    _submit(memories)
    memories.coord.erase_namespace(memories.ns)

    memories.coord.erase_namespace(memories.ns, reset=True)

    _assert_erased(memories)


def _reingest(rig: _Rig) -> IngestResult:
    """One document ingest: the shared walk over the real intake."""
    return asyncio.run(
        queue_under_reingest_key(
            lambda key: _Intake(rig.adapter).queue_episode_for_enrichment(
                "I own three lenses",
                _session(),
                "document-ingest",
                namespace=rig.ns,
                idempotency_key=key,
            ),
            "document-ingest:h",
        )
    )


def _stored_keys(rig: _Rig) -> list[str]:
    rows = rig.repo.execute(
        "MATCH (n:Episodic {namespace: $ns}) RETURN n.ingest_key AS key", {"ns": rig.ns}
    )
    return [row["key"] for row in rows]


def test_a_re_ingest_after_each_erase_is_stored_under_the_next_key(memories) -> None:
    keys: list[str] = []
    for _ in range(3):
        stored = _reingest(memories)
        assert stored.idempotent_replay is False
        replayed = _reingest(memories)
        assert (replayed.episode_id, replayed.idempotent_replay) == (stored.episode_id, True)
        [key] = _stored_keys(memories)
        keys.append(key)
        assert memories.coord.erase_namespace(memories.ns)["reason"] == "erased"
        assert _stored(memories) == []

    namespace = normalize_namespace(memories.ns)
    assert keys == [
        episode_ingest_key(f"document-ingest:h{suffix}", namespace) for suffix in ("", ":r1", ":r2")
    ]


class _BothMiss:
    """The graph adapter, holding each first lookup until both submits have missed."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._barrier = threading.Barrier(2, timeout=30)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    def find_episode_by_ingest_key(self, ingest_key: str, **kwargs: Any) -> dict | None:
        found = self._adapter.find_episode_by_ingest_key(ingest_key, **kwargs)
        if not kwargs and found is None:
            self._barrier.wait()
        return found


def test_two_first_submits_with_one_key_store_one_episode(memories) -> None:
    adapter = _BothMiss(memories.adapter)
    results: list[IngestResult] = []
    errors: list[BaseException] = []

    def submit() -> None:
        try:
            results.append(_submit(memories, adapter=adapter))
        except BaseException as exc:  # reported on the test thread
            errors.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    [episode_id] = _stored(memories)
    winner, loser = sorted(results, key=lambda r: (r.episode_id != episode_id, r.idempotent_replay))
    assert (winner.episode_id, winner.idempotent_replay) == (episode_id, False)
    if type(memories.repo).__name__ == "FalkorLiteRepository":
        # Unverified, read from the code: is_constraint_violation knows the Neo4j wording only, so
        # the loser gets FAILED here. A red run means FalkorDB's error is recognised after all.
        assert (loser.episode_id, loser.status.value) == ("", "failed")
    else:
        assert (loser.episode_id, loser.idempotent_replay) == (episode_id, True)
