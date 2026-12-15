"""Torn and historical lease files (audit drafts 068, 076).

Invariant: a torn lease file never wedges `acquire`, and a lease write is never observable half
done. Counterexamples: a crash that left an empty `<N>.json` used to make every later claim compute
generation N, lose `O_EXCL` to the torn file and be refused as "held" forever.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from menhir.snapshot.extraction_lease import LeaseError, LeaseStore

pytestmark = pytest.mark.unit

_TTL = 60.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def store(tmp_path: Path, clock: _Clock) -> LeaseStore:
    return LeaseStore(tmp_path / "leases", ttl_s=_TTL, clock=clock)


def _files(store: LeaseStore) -> list[str]:
    return sorted(p.name for p in store._project_dir("proj").iterdir())


@pytest.mark.parametrize("torn", ["", '{"upload_id": "x", "ow', "not json"])
def test_a_torn_highest_file_does_not_wedge_acquire(
    store: LeaseStore, clock: _Clock, torn: str
) -> None:
    first = store.acquire(project_key="proj", upload_id="u1", owner="a")
    (store._project_dir("proj") / f"{first.generation + 1:012d}.json").write_text(
        torn, encoding="utf-8"
    )
    clock.now += _TTL + 1

    second = store.acquire(project_key="proj", upload_id="u2", owner="b")

    assert second.generation == first.generation + 2
    store.check(second)


def test_a_torn_file_is_never_trusted_as_a_live_claim(store: LeaseStore) -> None:
    first = store.acquire(project_key="proj", upload_id="u1", owner="a")
    (store._project_dir("proj") / f"{first.generation + 1:012d}.json").write_text(
        "", encoding="utf-8"
    )

    with pytest.raises(LeaseError) as stale:
        store.check(first)
    assert stale.value.code == "snapshot.lease.superseded"


def test_renew_and_release_leave_no_stray_files_and_stay_valid_json(
    store: LeaseStore, clock: _Clock
) -> None:
    lease = store.acquire(project_key="proj", upload_id="u1", owner="a")
    clock.now += 10
    renewed = store.renew(lease)
    store.release(renewed)

    names = _files(store)
    assert names == [f"{lease.generation:012d}.json"]
    stored = json.loads((store._project_dir("proj") / names[0]).read_text(encoding="utf-8"))
    assert stored["expires_at"] == 0.0


def test_a_failed_atomic_replace_leaves_the_old_lease_intact(
    store: LeaseStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = store.acquire(project_key="proj", upload_id="u1", owner="a")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("menhir.snapshot.extraction_lease.os.replace", boom)
    with pytest.raises(OSError):
        store.renew(lease)
    monkeypatch.undo()

    store.check(lease)
    assert _files(store) == [f"{lease.generation:012d}.json"]


def test_superseded_generations_are_pruned_and_generations_stay_monotonic(
    store: LeaseStore, clock: _Clock
) -> None:
    generations = []
    for index in range(5):
        lease = store.acquire(project_key="proj", upload_id=f"u{index}", owner="a")
        generations.append(lease.generation)
        store.release(lease)

    assert generations == [1, 2, 3, 4, 5]
    assert _files(store) == [f"{5:012d}.json"]
    assert store.acquire(project_key="proj", upload_id="u9", owner="a").generation == 6
