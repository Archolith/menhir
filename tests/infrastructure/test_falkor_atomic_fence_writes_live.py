"""Live FalkorDBLite proof that every fence write is one all-or-nothing statement.

On FalkorDB a missed guard or a run-time error after the write clauses leaves both fences and
all markers unchanged for a seal bump, attempt take, attempt release, memory release and epoch
bump. The forced error rewrites only the final ``RETURN`` of the multi-key write statement.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import erasure_fence as fences
from menhir.infrastructure import erasure_fence_attempts as attempts
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.falkor import FalkorLiteRepository

pytestmark = pytest.mark.online

OP = "op-atomic"
ATTEMPT = "attempt-one"
ENTRY = attempts.attempt_entry(OP, ATTEMPT)
A = "ns-a"
B = "ns-b"
LOCKED = "2000-01-01T00:00:00+00:00"
SEALED = "1999-01-01T00:00:00+00:00"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "atomic-fences.rdb")
    try:
        yield store
    finally:
        store.close()


def _create_fence(
    repo: FalkorLiteRepository,
    key: str,
    *,
    epoch: int,
    ops: list[str],
    entries: list[str],
    zero: int | None = None,
) -> None:
    repo.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $key, generation: 0, "
        "erasure_epoch: $epoch, erasing_ops: $ops, erasing_attempts: $entries, "
        "locked_at: $locked, last_seal_at: $sealed, lock_nonce: 'seed'})",
        params={
            "key": key,
            "epoch": epoch,
            "ops": ops,
            "entries": entries,
            "locked": LOCKED,
            "sealed": SEALED,
        },
    )
    if zero is not None:
        repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) SET f.zero = $zero",
            params={"key": key, "zero": zero},
        )


def _create_marker(
    repo: FalkorLiteRepository,
    *,
    op_id: str,
    key: str,
    subject_uuid: str,
    sealed_epoch: int | None,
) -> None:
    props = "op_id: $op_id, namespace_key: $key, subject_uuid: $subject"
    params: dict[str, Any] = {"op_id": op_id, "key": key, "subject": subject_uuid}
    if sealed_epoch is not None:
        props += ", sealed_epoch: $sealed"
        params["sealed"] = sealed_epoch
    repo.execute(f"CREATE (:ErasureMarker {{{props}}})", params=params)


def _seed_markers(repo: FalkorLiteRepository, key: str, primary_count: int) -> None:
    for index in range(primary_count):
        _create_marker(
            repo,
            op_id=OP,
            key=key,
            subject_uuid=f"{key}-primary-{index}",
            sealed_epoch=1,
        )
    _create_marker(repo, op_id=OP, key=key, subject_uuid=f"{key}-unsealed", sealed_epoch=None)
    _create_marker(
        repo, op_id="other-op", key=key, subject_uuid=f"{key}-other-op", sealed_epoch=1
    )


def _fence_state(repo: FalkorLiteRepository, key: str) -> dict[str, Any]:
    """The fence fields the statements own; a missing fence reads as a refused-take epoch 0."""
    rows = repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "RETURN f.erasure_epoch AS epoch, f.erasing_ops AS ops, "
        "f.erasing_attempts AS entries, f.locked_at AS locked_at, "
        "f.last_seal_at AS last_seal_at",
        params={"key": key},
    )
    if not rows:
        return {
            "epoch": 0,
            "ops": [],
            "entries": [],
            "locked_at": None,
            "last_seal_at": None,
        }
    row = rows[0]
    return {
        "epoch": int(row.get("epoch") or 0),
        "ops": list(row.get("ops") or []),
        "entries": list(row.get("entries") or []),
        "locked_at": row.get("locked_at"),
        "last_seal_at": row.get("last_seal_at"),
    }


def _fence_states(repo: FalkorLiteRepository) -> dict[str, dict[str, Any]]:
    return {key: _fence_state(repo, key) for key in (A, B)}


def _marker_state(repo: FalkorLiteRepository) -> list[tuple[Any, ...]]:
    rows = repo.execute(
        "MATCH (m:ErasureMarker) "
        "RETURN m.namespace_key AS key, m.op_id AS op_id, m.subject_uuid AS subject, "
        "m.sealed_epoch AS sealed_epoch, m.released_epoch AS released_epoch, "
        "m.cascade_done AS cascade_done"
    )
    return sorted(
        (
            str(row.get("key")),
            str(row.get("op_id")),
            str(row.get("subject")),
            row.get("sealed_epoch"),
            row.get("released_epoch"),
            row.get("cascade_done"),
        )
        for row in rows
    )


def _released_state(repo: FalkorLiteRepository, subject_uuid: str) -> tuple[Any, Any]:
    rows = repo.execute(
        "MATCH (m:ErasureMarker {subject_uuid: $subject}) "
        "RETURN m.released_epoch AS released_epoch, m.cascade_done AS cascade_done",
        params={"subject": subject_uuid},
    )
    assert len(rows) == 1
    return rows[0].get("released_epoch"), rows[0].get("cascade_done")


def _assert_released(
    repo: FalkorLiteRepository, key: str, primary_count: int, epoch: int
) -> None:
    for index in range(primary_count):
        released, cascade = _released_state(repo, f"{key}-primary-{index}")
        assert released == epoch
        assert cascade is True
    released, cascade = _released_state(repo, f"{key}-unsealed")
    assert released is None and not cascade
    released, cascade = _released_state(repo, f"{key}-other-op")
    assert released is None and not cascade


def _force_error_return(query: str, second_key: str) -> str:
    if "UNWIND $items" not in query:
        return query
    index = query.rfind("RETURN ")
    if index < 0:
        return query
    replacement = (
        "RETURN f.namespace_key AS key, 1 / (CASE WHEN f.namespace_key = "
        f"'{second_key}' THEN f.zero ELSE 1 END) AS epoch"
    )
    return query[:index] + replacement


class _ErrorReturnRepo:
    """Test executor: forward to the repo and rewrite the multi-key write's final RETURN."""

    cypher_engine = "falkor"

    def __init__(self, repo: FalkorLiteRepository, second_key: str) -> None:
        self._repo = repo
        self._second_key = second_key
        self.fence_locks = repo.fence_locks
        self.rewritten_queries: list[str] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        rewritten = _force_error_return(query, self._second_key)
        if rewritten != query:
            self.rewritten_queries.append(rewritten)
        return self._repo.execute(rewritten, params, **kwargs)

    def execute_write(self, work: Callable[[Any], Any], **kwargs: Any) -> Any:
        return self._repo.execute_write(work, **kwargs)


def _assert_forced_error_rolls_back(
    repo: FalkorLiteRepository, action: Callable[[Any], Any]
) -> None:
    before_fences = _fence_states(repo)
    before_markers = _marker_state(repo)
    executor = _ErrorReturnRepo(repo, B)
    with pytest.raises(Exception) as caught:
        action(executor)
    assert "Division by zero" in str(caught.value)
    assert len(executor.rewritten_queries) == 1
    assert "1 / (CASE WHEN" in executor.rewritten_queries[0]
    assert _fence_states(repo) == before_fences
    assert _marker_state(repo) == before_markers


def test_seal_bump_updates_both_fences_in_one_statement(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(
        repo,
        A,
        epoch=2,
        ops=[],
        entries=[attempts.attempt_entry(OP, "old"), "other-op:keep"],
    )
    _create_fence(repo, B, epoch=5, ops=[OP], entries=[attempts.attempt_entry(OP, "old")])

    epoch = fences._lock_and_bump(repo, [B, A, A], OP, "nonce-seal", native=True)

    assert epoch == 6
    a, b = _fence_state(repo, A), _fence_state(repo, B)
    assert a["epoch"] == 3 and b["epoch"] == 6
    assert a["ops"] == [OP] and b["ops"] == [OP]
    assert a["entries"] == ["other-op:keep"] and b["entries"] == []
    assert a["locked_at"] not in (None, LOCKED)
    assert b["locked_at"] not in (None, LOCKED)
    assert a["last_seal_at"] not in (None, SEALED)
    assert b["last_seal_at"] not in (None, SEALED)


def test_attempt_take_updates_both_fences_in_one_statement(
    repo: FalkorLiteRepository,
) -> None:
    old_entry = attempts.attempt_entry(OP, "old")
    _create_fence(repo, A, epoch=2, ops=["other-op"], entries=[old_entry, "other-op:keep"])
    _create_fence(repo, B, epoch=3, ops=[OP], entries=[old_entry])

    epochs = attempts._take_locked(
        repo, {A: False, B: True}, OP, ATTEMPT, {A: 2, B: 3}, dialect=FALKOR
    )

    assert epochs == {A: 3, B: 4}
    a, b = _fence_state(repo, A), _fence_state(repo, B)
    assert a["epoch"] == 3 and b["epoch"] == 4
    assert a["ops"] == ["other-op", OP] and b["ops"] == [OP]
    assert a["entries"] == ["other-op:keep", ENTRY] and b["entries"] == [ENTRY]
    assert a["locked_at"] not in (None, LOCKED)
    assert b["locked_at"] not in (None, LOCKED)
    assert a["last_seal_at"] not in (None, SEALED)
    assert b["last_seal_at"] not in (None, SEALED)


@pytest.mark.parametrize(("count_a", "count_b"), [(0, 1), (2, 0), (1, 2)])
def test_attempt_release_updates_both_fences_and_primary_markers(
    repo: FalkorLiteRepository, count_a: int, count_b: int
) -> None:
    _create_fence(
        repo, A, epoch=2, ops=[OP, "other-op"], entries=[ENTRY, "other-op:keep"]
    )
    _create_fence(repo, B, epoch=4, ops=[OP], entries=[ENTRY])
    _seed_markers(repo, A, count_a)
    _seed_markers(repo, B, count_b)

    result = attempts._release_attempt_locked(repo, OP, ENTRY, [B, A], dialect=FALKOR)

    assert result == attempts.ReleaseResult(released=[A, B], attempt_lost=False)
    a, b = _fence_state(repo, A), _fence_state(repo, B)
    assert a["epoch"] == 3 and b["epoch"] == 5
    assert a["ops"] == ["other-op"] and b["ops"] == []
    assert a["entries"] == ["other-op:keep"] and b["entries"] == []
    assert a["locked_at"] not in (None, LOCKED)
    assert b["locked_at"] not in (None, LOCKED)
    assert a["last_seal_at"] == SEALED and b["last_seal_at"] == SEALED
    _assert_released(repo, A, count_a, 3)
    _assert_released(repo, B, count_b, 5)


@pytest.mark.parametrize(("count_a", "count_b"), [(0, 1), (2, 0), (1, 2)])
def test_memory_release_updates_both_fences_and_primary_markers(
    repo: FalkorLiteRepository, count_a: int, count_b: int
) -> None:
    old_entry = attempts.attempt_entry(OP, "old")
    _create_fence(
        repo,
        A,
        epoch=2,
        ops=[OP, "other-op"],
        entries=[ENTRY, old_entry, "other-op:keep"],
    )
    _create_fence(repo, B, epoch=4, ops=[OP], entries=[ENTRY, old_entry])
    _seed_markers(repo, A, count_a)
    _seed_markers(repo, B, count_b)

    released = fences._release_memory_body(repo, OP, native=True, keys=[B, A])

    assert released == [A, B]
    a, b = _fence_state(repo, A), _fence_state(repo, B)
    assert a["epoch"] == 3 and b["epoch"] == 5
    assert a["ops"] == ["other-op"] and b["ops"] == []
    assert a["entries"] == ["other-op:keep"] and b["entries"] == []
    assert a["locked_at"] not in (None, LOCKED)
    assert b["locked_at"] not in (None, LOCKED)
    assert a["last_seal_at"] == SEALED and b["last_seal_at"] == SEALED
    _assert_released(repo, A, count_a, 3)
    _assert_released(repo, B, count_b, 5)


def test_epoch_bump_updates_both_fences_in_one_statement(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=1, ops=[OP, "other-op"], entries=[ENTRY])
    _create_fence(repo, B, epoch=4, ops=["other-op"], entries=["other-op:keep"])
    before_a, before_b = _fence_state(repo, A), _fence_state(repo, B)

    epochs = fences.bump_epochs(repo, {B, A})

    assert epochs == {A: 2, B: 5}
    a, b = _fence_state(repo, A), _fence_state(repo, B)
    assert a["epoch"] == 2 and b["epoch"] == 5
    assert a["ops"] == before_a["ops"] and a["entries"] == before_a["entries"]
    assert b["ops"] == before_b["ops"] and b["entries"] == before_b["entries"]
    assert a["locked_at"] not in (None, LOCKED)
    assert b["locked_at"] not in (None, LOCKED)
    assert a["last_seal_at"] == SEALED and b["last_seal_at"] == SEALED


@pytest.mark.parametrize("miss", ["stale_epoch", "not_listed"])
def test_attempt_take_guard_miss_leaves_both_fences_and_markers_unchanged(
    repo: FalkorLiteRepository, miss: str
) -> None:
    if miss == "stale_epoch":
        _create_fence(repo, A, epoch=2, ops=[], entries=[])
        _create_fence(repo, B, epoch=3, ops=[OP], entries=[])
        expected = {A: 1, B: 3}
    else:
        _create_fence(repo, A, epoch=2, ops=[], entries=[])
        _create_fence(repo, B, epoch=3, ops=["other-op"], entries=[])
        expected = {A: 2, B: 3}
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)
    before_fences = _fence_states(repo)
    before_markers = _marker_state(repo)

    with pytest.raises(attempts._Retry):
        attempts._take_locked(
            repo, {A: False, B: True}, OP, ATTEMPT, expected, dialect=FALKOR
        )

    assert _fence_states(repo) == before_fences
    assert _marker_state(repo) == before_markers


def test_attempt_release_guard_miss_leaves_both_fences_and_markers_unchanged(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[OP], entries=[ENTRY])
    _create_fence(
        repo, B, epoch=3, ops=[OP], entries=[attempts.attempt_entry(OP, "other")]
    )
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)
    before_fences = _fence_states(repo)
    before_markers = _marker_state(repo)

    with pytest.raises(attempts._Retry):
        attempts._release_attempt_locked(repo, OP, ENTRY, [A, B], dialect=FALKOR)

    assert _fence_states(repo) == before_fences
    assert _marker_state(repo) == before_markers


def test_seal_bump_error_after_set_rolls_back_both_fences_and_markers(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[], entries=[])
    _create_fence(repo, B, epoch=4, ops=[OP], entries=[ENTRY], zero=0)
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)

    def action(tx: Any) -> Any:
        return fences._lock_and_bump(tx, [A, B], OP, "nonce", native=True)

    _assert_forced_error_rolls_back(repo, action)


def test_attempt_take_error_after_set_rolls_back_both_fences_and_markers(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[], entries=[])
    _create_fence(repo, B, epoch=3, ops=[OP], entries=[], zero=0)
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)

    def action(tx: Any) -> Any:
        return attempts._take_locked(
            tx, {A: False, B: True}, OP, ATTEMPT, {A: 2, B: 3}, dialect=FALKOR
        )

    _assert_forced_error_rolls_back(repo, action)


def test_attempt_release_error_after_set_rolls_back_both_fences_and_markers(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[OP], entries=[ENTRY])
    _create_fence(repo, B, epoch=4, ops=[OP], entries=[ENTRY], zero=0)
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)

    def action(tx: Any) -> Any:
        return attempts._release_attempt_locked(tx, OP, ENTRY, [A, B], dialect=FALKOR)

    _assert_forced_error_rolls_back(repo, action)


def test_memory_release_error_after_set_rolls_back_both_fences_and_markers(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[OP], entries=[ENTRY])
    _create_fence(repo, B, epoch=4, ops=[OP], entries=[ENTRY], zero=0)
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)

    def action(tx: Any) -> Any:
        return fences._release_memory_body(tx, OP, native=True, keys=[A, B])

    _assert_forced_error_rolls_back(repo, action)


def test_epoch_bump_error_after_set_rolls_back_both_fences_and_markers(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[OP], entries=[])
    _create_fence(repo, B, epoch=4, ops=["other-op"], entries=[ENTRY], zero=0)
    _seed_markers(repo, A, 1)
    _seed_markers(repo, B, 1)

    def action(tx: Any) -> Any:
        return fences.bump_epochs(tx, {A, B})

    _assert_forced_error_rolls_back(repo, action)


def test_attempt_take_creates_a_missing_fence_beside_an_existing_one(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[], entries=[])

    epochs = attempts._take_locked(
        repo, {A: False, B: False}, OP, ATTEMPT, {A: 2, B: 0}, dialect=FALKOR
    )

    assert epochs == {A: 3, B: 1}
    for key in (A, B):
        state = _fence_state(repo, key)
        assert state["ops"] == [OP] and state["entries"] == [ENTRY]


def test_memory_release_skips_a_fence_that_no_longer_lists_the_op(
    repo: FalkorLiteRepository,
) -> None:
    _create_fence(repo, A, epoch=2, ops=[OP], entries=[ENTRY])
    _create_fence(repo, B, epoch=4, ops=["other-op"], entries=["other-op:keep"])
    before_b = _fence_state(repo, B)

    assert fences._release_memory_body(repo, OP, native=True, keys=[A, B]) == [A]

    assert _fence_state(repo, A)["ops"] == []
    assert _fence_state(repo, B) == before_b


@pytest.mark.parametrize("write", ["take", "release"])
def test_a_duplicate_fence_does_not_stand_in_for_a_missed_guard(
    repo: FalkorLiteRepository, write: str
) -> None:
    ops, entries = ([OP], [ENTRY]) if write == "release" else ([], [])
    for _ in range(2):
        _create_fence(repo, A, epoch=2, ops=ops, entries=entries)
    _create_fence(repo, B, epoch=9, ops=["other-op"], entries=[])
    before = _fence_states(repo)

    with pytest.raises(attempts._Retry):
        if write == "take":
            attempts._take_locked(
                repo, {A: False, B: False}, OP, ATTEMPT, {A: 2, B: 3}, dialect=FALKOR
            )
        else:
            attempts._release_attempt_locked(repo, OP, ENTRY, [A, B], dialect=FALKOR)

    assert _fence_states(repo) == before
