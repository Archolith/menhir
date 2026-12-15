"""Canonical-view CAS, root lease transitions and sweep liveness, on Neo4j and FalkorDB.

Audit batch 25 (drafts 064-067, 074). The Neo4j-only tests hold a real write lock in one
transaction while the code under test runs in another thread, which is the only way to make the
read-committed interleaving deterministic instead of hoping a race shows up.

Each invariant, and the counterexample that fails on the unpatched code:

* A CAS on generation G commits only if no concurrent writer committed G' since the read -- a
  publisher that read G, blocked on the view's lock, and woke to find G+1 must be refused.
* An expired lease is never renewed or completed, and a retire is never decided on a lease that a
  concurrent renew has just extended -- the lock comes BEFORE the WHERE that authorises the write.
* `publish_root(expected_generation != 0)` on a never-promoted view commits nothing.
* A sweep always makes progress: purged tombstones and the view's own roots never fill the LIMIT.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from menhir.snapshot.canonical_view import (
    CANONICAL_VIEW_CONSTRAINTS,
    ERR_VIEW_SUPERSEDED,
    ViewError,
    publish_root,
    read_view,
    restore_previous,
)
from menhir.snapshot.view_root import (
    ERR_ROOT_NOT_BUILDING,
    ROOT_ABANDONED,
    ROOT_BUILDING,
    SNAPSHOT_NODE_LABEL,
    VIEW_ROOT_CONSTRAINTS,
    VIEW_ROOT_PROPERTY,
    RootError,
    begin_root,
    complete_root,
    read_root,
    renew_root,
    retire_root,
    sweep_view_roots,
)

pytestmark = [pytest.mark.online, pytest.mark.timeout(120)]

VIEW = "canonical"


@pytest.fixture(params=["neo4j", "falkor"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, object]]:
    if request.param == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        for statement in [*CANONICAL_VIEW_CONSTRAINTS, *VIEW_ROOT_CONSTRAINTS]:
            repo.execute(statement, {})
        yield "neo4j", repo
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "views.rdb")
        try:
            yield "falkor", repo
        finally:
            repo.close()


@pytest.fixture
def repo(engine):
    return engine[1]


@pytest.fixture
def pid() -> str:
    return f"p4-test-{uuid.uuid4().hex[:8]}"


def _complete_root(repo, pid: str) -> str:
    root = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id=uuid.uuid4().hex)
    complete_root(repo, root_id=root.root_id)
    return root.root_id


def _expire(repo, root_id: str) -> None:
    repo.execute("MATCH (r:ViewRoot {root_id: $root}) SET r.lease_expires_at = 0", {"root": root_id})


def _nodes(repo, pid: str, root_id: str, count: int = 2) -> None:
    repo.execute(
        f"UNWIND range(1, $n) AS i CREATE (:{SNAPSHOT_NODE_LABEL} "
        f"{{{VIEW_ROOT_PROPERTY}: $root, project_id: $pid, structure_path: 'f' + toString(i)}})",
        {"n": count, "root": root_id, "pid": pid},
    )


def _node_count(repo, root_id: str) -> int:
    rows = repo.execute(
        f"MATCH (n:{SNAPSHOT_NODE_LABEL}) WHERE n.{VIEW_ROOT_PROPERTY} = $root RETURN count(n) AS c",
        {"root": root_id},
    )
    return int(rows[0]["c"])


# --- 074: a refused publish commits nothing ----------------------------------------------------


def test_publishing_against_a_nonzero_generation_on_an_unpromoted_project_creates_no_view(
    repo, pid
) -> None:
    root_id = _complete_root(repo, pid)

    with pytest.raises(ViewError) as refused:
        publish_root(repo, project_id=pid, view_key=VIEW, root_id=root_id, expected_generation=3)

    assert refused.value.code == ERR_VIEW_SUPERSEDED
    assert read_view(repo, project_id=pid, view_key=VIEW) is None
    rows = repo.execute(
        "MATCH (v:CanonicalView {project_id: $pid}) RETURN count(v) AS c", {"pid": pid}
    )
    assert rows[0]["c"] == 0


def test_the_first_publish_still_creates_the_view_at_generation_one(repo, pid) -> None:
    root_id = _complete_root(repo, pid)

    pointer = publish_root(
        repo, project_id=pid, view_key=VIEW, root_id=root_id, expected_generation=0
    )

    assert (pointer.generation, pointer.current_root) == (1, root_id)


# --- 066: an expired lease is never renewed or completed ---------------------------------------


def test_an_expired_lease_cannot_be_renewed(repo, pid) -> None:
    root = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="s")
    _expire(repo, root.root_id)

    with pytest.raises(RootError) as refused:
        renew_root(repo, root_id=root.root_id)

    assert refused.value.code == ERR_ROOT_NOT_BUILDING
    record = read_root(repo, root_id=root.root_id)
    assert record is not None and not record.lease_live and record.state == ROOT_BUILDING


def test_a_live_lease_can_still_be_renewed(repo, pid) -> None:
    root = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="s", lease_seconds=5)

    renewed = renew_root(repo, root_id=root.root_id, lease_seconds=900)

    assert renewed.lease_live


# --- 067: the sweep always makes progress ------------------------------------------------------


def test_purged_empty_roots_do_not_starve_the_sweep_and_are_not_counted(repo, pid) -> None:
    repo.execute(
        "UNWIND range(1, 55) AS i CREATE (:ViewRoot {root_id: $prefix + toString(i), "
        "project_id: $pid, view_key: $vk, state: $abandoned, lease_expires_at: 1, retired_at: i})",
        {"prefix": f"vr-{pid}-", "pid": pid, "vk": VIEW, "abandoned": ROOT_ABANDONED},
    )
    stale = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="stale")
    _nodes(repo, pid, stale.root_id, count=3)
    _expire(repo, stale.root_id)

    reports = [sweep_view_roots(repo, project_id=pid) for _ in range(3)]

    assert _node_count(repo, stale.root_id) == 0
    record = read_root(repo, root_id=stale.root_id)
    assert record is not None and record.state == ROOT_ABANDONED
    assert sum(r.purged_roots for r in reports) == 1
    assert sum(r.purged_nodes for r in reports) == 3
    assert reports[-1].examined == 0


def test_the_views_own_roots_do_not_occupy_the_sweep_limit(repo, pid) -> None:
    first = _complete_root(repo, pid)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=first, expected_generation=0)
    second = _complete_root(repo, pid)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=second, expected_generation=1)
    for root_id in (first, second):
        _nodes(repo, pid, root_id)
        _expire(repo, root_id)
    stale = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="stale")
    _nodes(repo, pid, stale.root_id)
    _expire(repo, stale.root_id)

    report = sweep_view_roots(repo, project_id=pid, limit=1)

    assert (report.examined, report.retired) == (1, 1)
    assert _node_count(repo, stale.root_id) == 0
    assert _node_count(repo, first) == 2 and _node_count(repo, second) == 2


def test_restore_previous_still_flips_back(repo, pid) -> None:
    first = _complete_root(repo, pid)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=first, expected_generation=0)
    second = _complete_root(repo, pid)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=second, expected_generation=1)

    restored = restore_previous(repo, project_id=pid, view_key=VIEW, expected_generation=2)

    assert (restored.generation, restored.current_root) == (3, first)


# --- Neo4j only: deterministic read-committed interleavings -----------------------------------


class _Blocked:
    """Runs `work` in a thread and records whether it finished, so a test can prove it WAITED."""

    def __init__(self, work) -> None:
        self.outcome: object = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(work,))
        self.thread.start()
        time.sleep(1.0)

    def _run(self, work) -> None:
        try:
            self.outcome = work()
        except BaseException as exc:  # noqa: BLE001 - the test inspects whatever the code raised
            self.error = exc

    @property
    def waiting(self) -> bool:
        return self.thread.is_alive()

    def join(self) -> None:
        self.thread.join(timeout=30)
        assert not self.thread.is_alive()


def _holding(repo, statement: str, params: dict):
    """Open a transaction that has run `statement` (taking its locks) but not committed."""
    session = repo._get_driver().session()
    tx = session.begin_transaction()
    tx.run(statement, **params).consume()
    return session, tx


def _commit(session, tx) -> None:
    tx.commit()
    session.close()


def test_a_publisher_that_read_a_stale_generation_blocks_then_is_refused(engine, pid) -> None:
    name, repo = engine
    if name != "neo4j":
        pytest.skip("needs two concurrent transactions; Falkor serialises writers")
    first = _complete_root(repo, pid)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=first, expected_generation=0)
    mine, winner = _complete_root(repo, pid), _complete_root(repo, pid)

    # The competing publisher has taken the view's lock and will commit generation 2.
    session, tx = _holding(
        repo,
        "MATCH (v:CanonicalView {project_id: $pid}) "
        "SET v.previous_root = v.current_root, v.current_root = $winner, v.generation = 2",
        {"pid": pid, "winner": winner},
    )
    loser = _Blocked(
        lambda: publish_root(
            repo, project_id=pid, view_key=VIEW, root_id=mine, expected_generation=1
        )
    )
    assert loser.waiting, "the publisher must wait for the view's write lock before reading it"
    _commit(session, tx)
    loser.join()

    assert isinstance(loser.error, ViewError) and loser.error.code == ERR_VIEW_SUPERSEDED
    pointer = read_view(repo, project_id=pid, view_key=VIEW)
    assert pointer is not None and (pointer.generation, pointer.current_root) == (2, winner)


def test_a_restore_that_read_a_stale_generation_blocks_then_is_refused(engine, pid) -> None:
    name, repo = engine
    if name != "neo4j":
        pytest.skip("needs two concurrent transactions; Falkor serialises writers")
    first, second, third = (_complete_root(repo, pid) for _ in range(3))
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=first, expected_generation=0)
    publish_root(repo, project_id=pid, view_key=VIEW, root_id=second, expected_generation=1)

    session, tx = _holding(
        repo,
        "MATCH (v:CanonicalView {project_id: $pid}) "
        "SET v.previous_root = v.current_root, v.current_root = $third, v.generation = 3",
        {"pid": pid, "third": third},
    )
    loser = _Blocked(
        lambda: restore_previous(
            repo, project_id=pid, view_key=VIEW, expected_generation=2
        )
    )
    assert loser.waiting
    _commit(session, tx)
    loser.join()

    assert isinstance(loser.error, ViewError) and loser.error.code == ERR_VIEW_SUPERSEDED
    pointer = read_view(repo, project_id=pid, view_key=VIEW)
    assert pointer is not None and (pointer.generation, pointer.current_root) == (3, third)


def test_complete_is_refused_when_the_lease_expires_while_it_waits_for_the_lock(
    engine, pid
) -> None:
    name, repo = engine
    if name != "neo4j":
        pytest.skip("needs two concurrent transactions; Falkor serialises writers")
    root = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="s", lease_seconds=900)

    session, tx = _holding(
        repo,
        "MATCH (r:ViewRoot {root_id: $root}) SET r.lease_expires_at = 0",
        {"root": root.root_id},
    )
    late = _Blocked(lambda: complete_root(repo, root_id=root.root_id))
    assert late.waiting
    _commit(session, tx)
    late.join()

    assert isinstance(late.error, RootError) and late.error.code == ERR_ROOT_NOT_BUILDING
    assert read_root(repo, root_id=root.root_id).state == ROOT_BUILDING


def test_retire_is_refused_when_a_renew_lands_while_it_waits_for_the_lock(engine, pid) -> None:
    name, repo = engine
    if name != "neo4j":
        pytest.skip("needs two concurrent transactions; Falkor serialises writers")
    root = begin_root(repo, project_id=pid, view_key=VIEW, snapshot_id="s")
    _expire(repo, root.root_id)

    session, tx = _holding(
        repo,
        "MATCH (r:ViewRoot {root_id: $root}) SET r.lease_expires_at = timestamp() + 600000",
        {"root": root.root_id},
    )
    sweeper = _Blocked(lambda: retire_root(repo, root_id=root.root_id))
    assert sweeper.waiting
    _commit(session, tx)
    sweeper.join()

    assert sweeper.error is None and sweeper.outcome is False
    record = read_root(repo, root_id=root.root_id)
    assert record is not None and record.state == ROOT_BUILDING and record.lease_live
