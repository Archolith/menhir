"""Online fence-attempt tests (ADR 0028 step 1, unit 1) against a real fence node, both engines.

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``. Every
scenario runs on both engines via the ``engine`` parametrization. Marked ``online`` so CI runs them
(they are skipped locally without infrastructure), matching ``test_erasure_fence_seal_online.py``.
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time
import uuid as uuidlib
from pathlib import Path
from typing import Any

import pytest
from menhir.infrastructure import erasure_fence_attempts as attempts
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence import (
    ErasureAttemptLostError,
    ReleaseResult,
    attempt_entry,
    release_attempt,
    release_memory,
    release_orphaned_erasing_ops,
    seal_memory,
    seal_namespace,
    take_attempt,
    take_attempt_for_memory_replay,
    take_attempt_for_namespace_replay,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ERASURE_KIND

ENGINES = ["neo4j", "falkor"]


def _owns_true() -> bool:
    return True


def _owns_false() -> bool:
    return False


class _Rig:
    """A fence node plus the sidecar journal, on one engine."""

    def __init__(self, repo: Any, tmp_path: Path, engine: str) -> None:
        self.repo = repo
        self.engine = engine
        self.tag = f"att-{uuidlib.uuid4().hex[:8]}"
        self.ns = f"{self.tag}-ns"
        self.db = tmp_path / "attempts.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=self.db)
        self.subjects = ErasureSubjectStore(db_path=self.db)
        # Create ``erasure_subjects`` on its OWN connection now, before any test opens a write
        # transaction on ``self.db``: ``prepare_row`` would otherwise run the DDL on a second
        # connection while the test's transaction is open, which SQLite refuses as "database is
        # locked" (the four CI failures).
        self.subjects._ensure_ready()

    def fence(self) -> dict[str, Any]:
        return self.fence_at(self.ns)

    def fence_at(self, key: str) -> dict[str, Any]:
        rows = self.repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "RETURN coalesce(f.erasure_epoch, 0) AS epoch, "
            "coalesce(f.erasing_ops, []) AS ops, coalesce(f.erasing_attempts, []) AS attempts",
            params={"k": key},
        )
        if not rows:
            return {"epoch": 0, "ops": [], "attempts": []}
        return {
            "epoch": int(rows[0]["epoch"]),
            "ops": list(rows[0]["ops"] or []),
            "attempts": list(rows[0]["attempts"] or []),
        }

    def markers(self, uuid: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.repo.execute(
                "MATCH (m:ErasureMarker {subject_uuid: $u}) RETURN m.namespace_key AS key, "
                "m.op_id AS op_id, m.cascade_done AS cascade_done",
                params={"u": uuid},
            )
        ]

    def primary_marker(self, uuid: str, op_id: str) -> dict[str, Any]:
        """The primary marker row for ``uuid``: its ``released_epoch`` and ``cascade_done``."""
        rows = self.repo.execute(
            "MATCH (m:ErasureMarker {subject_uuid: $u, op_id: $op}) "
            "RETURN m.released_epoch AS released_epoch, m.cascade_done AS cascade_done",
            params={"u": uuid, "op": op_id},
        )
        return dict(rows[0]) if rows else {}

    def seed_episode(self, uuid: str) -> None:
        self.seed_episode_at(uuid, self.ns)

    def seed_episode_at(self, uuid: str, namespace: str) -> None:
        self.repo.execute(
            "CREATE (q:Episodic {uuid: $u, group_id: $ns, namespace: $ns, "
            "processing_state: 'READY', name: $u, content: $u})",
            params={"u": uuid, "ns": namespace},
        )

    def prepare_row(self, op_id: str) -> None:
        with connect_telemetry_db(self.db) as conn:
            self.journal.prepare(
                operation_kind=ERASURE_KIND,
                request_json=f'{{"op_id":"{op_id}","kind":"{ERASURE_KIND}","targets":[]}}',
                target_uuid=None,
                target_key=f"erasure:test:{op_id}",
                op_id=op_id,
                conn=conn,
            )
            self.subjects.record_subjects(op_id, [("NAMESPACE", self.ns)], conn=conn)
            conn.commit()

    def cleanup(self) -> None:
        # ``$tag`` is unique per rig, so the prefix matches cover the primary namespace and every
        # extra/twin namespace a test created (e.g. ``<tag>-ns2``).
        self.repo.execute(
            "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.turn_id STARTS WITH $tag "
            "OR n.group_id STARTS WITH $tag OR n.namespace STARTS WITH $tag "
            "OR n.namespace_key STARTS WITH $tag "
            "OR n.group_id = $ns OR n.namespace = $ns OR n.namespace_key = $ns DETACH DELETE n",
            params={"tag": self.tag, "ns": self.ns},
        )


@pytest.fixture(params=ENGINES)
def engine(request) -> str:
    return request.param


@pytest.fixture
def rig(engine, request, tmp_path):
    if engine == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        r = _Rig(repo, tmp_path, engine)
        try:
            yield r
        finally:
            r.cleanup()
        return

    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "attempts.rdb", database="menhir_attempts_test")
    r = _Rig(repo, tmp_path, engine)
    try:
        yield r
    finally:
        # Close the Lite server even when cleanup raises, so a failed test cannot leak the
        # process-wide embedded server into the next one.
        try:
            r.cleanup()
        finally:
            repo.close(force=True)


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_take_records_the_attempt_and_bumps_the_epoch(rig) -> None:
    op, attempt = uuidlib.uuid4().hex, uuidlib.uuid4().hex
    epoch = take_attempt(rig.repo, op, [rig.ns], attempt, _owns_true)
    assert epoch == 1
    fence = rig.fence()
    assert fence["ops"] == [op]
    assert fence["attempts"] == [attempt_entry(op, attempt)]


def _raw_fence(rig: _Rig, key: str) -> dict[str, Any]:
    """Every property of the fence except the lock nonce, which a refused write still sets."""
    rows = rig.repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) RETURN properties(f) AS props",
        params={"k": key},
    )
    return {k: v for k, v in dict(rows[0]["props"]).items() if k != "lock_nonce"}


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_take_initialises_a_new_fence(rig) -> None:
    take_attempt(rig.repo, uuidlib.uuid4().hex, [rig.ns], "A", _owns_true)
    fence = _raw_fence(rig, rig.ns)
    assert fence["generation"] == 0
    assert fence["created_at"] is not None


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("refusal", ["stale-epoch", "not-listed"])
def test_guarded_take_statement_refuses_and_changes_nothing(rig, refusal) -> None:
    """The engine itself refuses the write: a stale ``$epoch``, or ``$require_listed`` unlisted."""
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    if refusal == "not-listed":
        release_attempt(rig.repo, op, "A")
    before = _raw_fence(rig, rig.ns)
    epoch = rig.fence()["epoch"]
    dialect = dialect_for(rig.repo)
    params = {
        "key": rig.ns,
        "fence_nonce": uuidlib.uuid4().hex,
        "op_id": op,
        "entry": attempt_entry(op, "B"),
        "entry_prefix": f"{op}:",
        "require_listed": refusal == "not-listed",
        "epoch": epoch - 1 if refusal == "stale-epoch" else epoch,
        **dialect.now_params("fence_now"),
    }
    if dialect.native:  # one statement for every key
        params["items"] = [{k: params.pop(k) for k in ("key", "epoch", "require_listed")}]

    assert list(rig.repo.execute(attempts._take_write_cypher(dialect), params=params)) == []
    assert _raw_fence(rig, rig.ns) == before


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_seal_with_no_target_left_takes_and_releases_the_listing_fence(rig) -> None:
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)

    out = seal_memory(rig.repo, op, [], attempt_id="B", owns=_owns_true)

    assert out.namespace_keys == [rig.ns]
    assert rig.fence()["attempts"] == [attempt_entry(op, "B")]
    assert release_attempt(rig.repo, op, "B") == ReleaseResult(released=[rig.ns])
    assert rig.fence()["ops"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_take_replaces_a_previous_attempt_for_the_same_op(rig) -> None:
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    take_attempt(rig.repo, op, [rig.ns], "B", _owns_true)
    fence = rig.fence()
    assert fence["attempts"] == [attempt_entry(op, "B")]
    assert fence["ops"] == [op]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_lost_owns_writes_nothing(rig) -> None:
    op = uuidlib.uuid4().hex
    with pytest.raises(ErasureAttemptLostError):
        take_attempt(rig.repo, op, [rig.ns], "A", _owns_false)
    assert rig.fence() == {"epoch": 0, "ops": [], "attempts": []}


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_seal_namespace_records_the_attempt(rig) -> None:
    op = uuidlib.uuid4().hex
    out = seal_namespace(rig.repo, op, rig.ns, attempt_id="A", owns=_owns_true)
    assert out.namespace_keys == [rig.ns]
    fence = rig.fence()
    assert fence["ops"] == [op]
    assert fence["attempts"] == [attempt_entry(op, "A")]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_seal_memory_records_the_attempt_and_markers(rig) -> None:
    op, target = uuidlib.uuid4().hex, f"{rig.tag}-q"
    rig.seed_episode(target)
    out = seal_memory(rig.repo, op, [target], attempt_id="A", owns=_owns_true)
    assert out.namespace_keys == [rig.ns]
    fence = rig.fence()
    assert fence["ops"] == [op]
    assert fence["attempts"] == [attempt_entry(op, "A")]
    assert [m for m in rig.markers(target) if m["op_id"] == op]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_release_attempt_removes_op_and_entry(rig) -> None:
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    out = release_attempt(rig.repo, op, "A")
    assert out == ReleaseResult(released=[rig.ns], attempt_lost=False)
    fence = rig.fence()
    assert fence["ops"] == []
    assert fence["attempts"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_release_attempt_from_a_replaced_attempt_is_lost(rig) -> None:
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    take_attempt(rig.repo, op, [rig.ns], "B", _owns_true)  # replaces A
    out = release_attempt(rig.repo, op, "A")
    assert out == ReleaseResult(released=[], attempt_lost=True)
    fence = rig.fence()
    assert fence["ops"] == [op]
    assert fence["attempts"] == [attempt_entry(op, "B")]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_release_attempt_on_a_legacy_fence_is_lost_then_sweep_releases(rig) -> None:
    op = uuidlib.uuid4().hex
    rig.prepare_row(op)
    seal_namespace(rig.repo, op, rig.ns)  # legacy: no attempt entry
    out = release_attempt(rig.repo, op, "A")
    assert out == ReleaseResult(released=[], attempt_lost=True)
    assert rig.fence()["ops"] == [op]
    # The sweep releases by op id (via release_memory), which also drops the entry.
    assert release_memory(rig.repo, op) == [rig.ns]
    assert rig.fence()["ops"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_sweep_cleans_the_attempt_entry(rig) -> None:
    op = uuidlib.uuid4().hex
    rig.prepare_row(op)
    with connect_telemetry_db(rig.db) as conn:
        conn.execute("UPDATE graph_operations SET state = 'COMMITTED' WHERE op_id = ?", (op,))
        conn.commit()
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    assert rig.fence()["attempts"] == [attempt_entry(op, "A")]

    released = release_orphaned_erasing_ops(rig.repo, rig.journal)

    assert released == [op]
    fence = rig.fence()
    assert fence["ops"] == []
    assert fence["attempts"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_memory_replay_takes_the_marker_key(rig) -> None:
    op, target = uuidlib.uuid4().hex, f"{rig.tag}-q"
    rig.seed_episode(target)
    seal_memory(rig.repo, op, [target])  # legacy seal: marker exists, no attempt entry
    epoch = take_attempt_for_memory_replay(rig.repo, op, "A", _owns_true)
    assert epoch >= 1
    fence = rig.fence()
    assert fence["attempts"] == [attempt_entry(op, "A")]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_namespace_replay_never_opens_a_fence(rig) -> None:
    op = uuidlib.uuid4().hex
    # No fence lists the op: nothing is written, and no fence is created.
    assert take_attempt_for_namespace_replay(rig.repo, op, "A", _owns_true) == 0
    assert rig.fence() == {"epoch": 0, "ops": [], "attempts": []}


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_namespace_replay_takes_a_listing_fence(rig) -> None:
    op = uuidlib.uuid4().hex
    seal_namespace(rig.repo, op, rig.ns)  # legacy seal: op listed, no entry
    epoch = take_attempt_for_namespace_replay(rig.repo, op, "A", _owns_true)
    assert epoch == 2
    fence = rig.fence()
    assert fence["ops"] == [op]
    assert fence["attempts"] == [attempt_entry(op, "A")]


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_release_attempt_after_a_namespace_listing_is_lost(rig) -> None:
    """B5a/B4a: a replaced attempt's release after the op is listed changes nothing."""
    op = uuidlib.uuid4().hex
    seal_namespace(rig.repo, op, rig.ns)  # the op is listed (legacy seal, no attempt entry)
    before = rig.fence()

    out = release_attempt(rig.repo, op, "A")  # a replaced attempt: no entry to release

    assert out == ReleaseResult(released=[], attempt_lost=True)
    fence = rig.fence()
    assert fence["ops"] == [op]  # the fence stays closed
    assert fence["attempts"] == []
    assert fence["epoch"] == before["epoch"]  # the late release did not move the epoch


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_partial_seal_then_b_seals_a_second_target_holds_and_releases_both(rig) -> None:
    """B5c/B4e: A seals k1, then B seals a target on k2: B holds k1 and k2 and releases both."""
    op = uuidlib.uuid4().hex
    t1, ns2 = f"{rig.tag}-q1", f"{rig.tag}-ns2"
    t2 = f"{rig.tag}-q2"
    rig.seed_episode(t1)
    rig.seed_episode_at(t2, ns2)

    seal_memory(rig.repo, op, [t1], attempt_id="A", owns=_owns_true)  # A: partial, k1 only
    assert rig.fence()["attempts"] == [attempt_entry(op, "A")]

    out = seal_memory(rig.repo, op, [t2], attempt_id="B", owns=_owns_true)  # B: k2 target + k1 listing
    assert set(out.namespace_keys) == {rig.ns, ns2}
    assert rig.fence()["attempts"] == [attempt_entry(op, "B")]  # B re-claimed k1
    assert rig.fence_at(ns2)["attempts"] == [attempt_entry(op, "B")]

    released = release_attempt(rig.repo, op, "B")
    assert set(released.released) == {rig.ns, ns2}
    assert released.attempt_lost is False
    assert rig.fence()["ops"] == []
    assert rig.fence_at(ns2)["ops"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_late_take_after_take_plus_release_writes_nothing_when_owns_lost(rig) -> None:
    """B5c: a late take from a replaced attempt (lost ``owns``) writes nothing."""
    op = uuidlib.uuid4().hex
    take_attempt(rig.repo, op, [rig.ns], "A", _owns_true)
    release_attempt(rig.repo, op, "A")
    snapshot = rig.fence()
    assert snapshot == {"epoch": 2, "ops": [], "attempts": []}

    with pytest.raises(ErasureAttemptLostError):
        take_attempt(rig.repo, op, [rig.ns], "A", _owns_false)

    assert rig.fence() == snapshot  # the lost-owns take wrote nothing


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_two_key_take_and_release(rig) -> None:
    """B5c: a take over two keys records the attempt on both, and one release opens both."""
    op = uuidlib.uuid4().hex
    ns2 = f"{rig.tag}-ns2"

    epoch = take_attempt(rig.repo, op, [rig.ns, ns2], "A", _owns_true)

    assert epoch == 1
    for key in (rig.ns, ns2):
        fence = rig.fence_at(key)
        assert fence["ops"] == [op]
        assert fence["attempts"] == [attempt_entry(op, "A")]

    out = release_attempt(rig.repo, op, "A")

    assert set(out.released) == {rig.ns, ns2}
    assert rig.fence()["ops"] == []
    assert rig.fence_at(ns2)["ops"] == []


@pytest.mark.online
@pytest.mark.parametrize("engine", ENGINES)
def test_release_attempt_stamps_the_primary_marker(rig) -> None:
    """B5c: ``release_attempt`` stamps ``released_epoch`` (post-bump) and ``cascade_done``."""
    op, target = uuidlib.uuid4().hex, f"{rig.tag}-q"
    rig.seed_episode(target)
    seal_memory(rig.repo, op, [target], attempt_id="A", owns=_owns_true)

    out = release_attempt(rig.repo, op, "A")
    assert out == ReleaseResult(released=[rig.ns], attempt_lost=False)

    marker = rig.primary_marker(target, op)
    assert marker.get("cascade_done") is True
    # The epoch is bumped before the marker is stamped, so ``released_epoch`` is the post-bump value.
    assert marker.get("released_epoch") == rig.fence()["epoch"]


#: Bound on every wait in the release race: a stuck schedule fails the test instead of hanging.
_RACE_WAIT_S = 10.0


def _wait_until_blocked(driver: Any, database: str, tag: str) -> bool:
    """True once ``SHOW TRANSACTIONS`` reports a transaction blocked by B's uncommitted take.

    Only B is tagged: A runs through the repository, which sets no transaction metadata. Nothing
    else touches this test's fence, so whatever B blocks is A's release.
    """
    deadline = time.monotonic() + _RACE_WAIT_S
    with driver.session(database=database) as monitor:
        while time.monotonic() < deadline:
            rows = monitor.run(
                "SHOW TRANSACTIONS YIELD transactionId, status, metaData "
                "RETURN transactionId, status, metaData.attempt_race AS who"
            ).data()
            for b_id in [row["transactionId"] for row in rows if row["who"] == tag]:
                blocked_by_b = re.compile(rf"^Blocked by\b.*{re.escape(b_id)}(?!\d)")
                if any(blocked_by_b.search(str(row["status"])) for row in rows):
                    return True
            time.sleep(0.05)
    return False


@pytest.mark.online
def test_release_attempt_blocks_on_an_uncommitted_take_and_then_loses(
    test_neo4j_repo, tmp_path
) -> None:
    """Neo4j only: B holds the fence node lock with its take uncommitted while A releases.

    A's release blocks on the node lock, so it re-scans the entries only after B commits and must
    see B's entry, not the one it read before the lock: nothing is released and the epoch stays at
    B's bumped value.
    """
    neo4j = pytest.importorskip("neo4j")
    rig = _Rig(test_neo4j_repo, tmp_path, "neo4j")
    op = uuidlib.uuid4().hex
    tag = uuidlib.uuid4().hex
    database = os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j")
    driver = neo4j.GraphDatabase.driver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        auth=(
            os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
            os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        ),
    )
    b_locked = threading.Event()
    b_committed = threading.Event()
    outcomes: queue.Queue[tuple[str, Any]] = queue.Queue()
    try:
        take_attempt(test_neo4j_repo, op, [rig.ns], "A", _owns_true)  # A took it first
        assert rig.fence()["attempts"] == [attempt_entry(op, "A")]

        def writer_b() -> None:
            try:
                with driver.session(database=database) as session_b:
                    tx_b = session_b.begin_transaction(metadata={"attempt_race": tag})
                    tx_b.run(
                        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) "
                        "SET f.erasing_attempts = [e IN coalesce(f.erasing_attempts, []) "
                        "  WHERE NOT e STARTS WITH $entry_prefix] + [$entry], "
                        " f.erasing_ops = CASE WHEN $op_id IN coalesce(f.erasing_ops, []) "
                        "  THEN f.erasing_ops ELSE coalesce(f.erasing_ops, []) + [$op_id] END, "
                        " f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1",
                        key=rig.ns,
                        op_id=op,
                        entry=attempt_entry(op, "B"),
                        entry_prefix=f"{op}:",
                    ).consume()
                    b_locked.set()
                    if not b_committed.wait(timeout=_RACE_WAIT_S):
                        tx_b.rollback()
                        outcomes.put(("error", RuntimeError("B was never released to commit")))
                        return
                    tx_b.commit()
                outcomes.put(("ok", None))
            except Exception as exc:  # surfaced by the assertions below
                outcomes.put(("error", exc))

        def releaser_a() -> None:
            try:
                outcomes.put(("release", release_attempt(test_neo4j_repo, op, "A")))
            except Exception as exc:  # surfaced by the assertions below
                outcomes.put(("error", exc))

        thread_b = threading.Thread(target=writer_b)
        thread_b.start()
        thread_a = threading.Thread(target=releaser_a)
        try:
            assert b_locked.wait(timeout=_RACE_WAIT_S), "B never took the fence lock"
            thread_a.start()
            assert _wait_until_blocked(driver, database, tag), (
                "A's release never blocked on B's uncommitted fence write"
            )
            assert thread_a.is_alive(), "A's release finished before B committed"
        finally:
            b_committed.set()
            thread_b.join(timeout=_RACE_WAIT_S)
            if thread_a.ident is not None:
                thread_a.join(timeout=_RACE_WAIT_S)
        assert not thread_b.is_alive(), "B's transaction did not finish"
        assert not thread_a.is_alive(), "A's release did not finish"

        results: dict[str, Any] = {}
        while not outcomes.empty():
            kind, value = outcomes.get(timeout=_RACE_WAIT_S)
            results[kind] = value
        assert "error" not in results, results["error"]
        assert results["release"] == ReleaseResult(released=[], attempt_lost=True), results

        fence = rig.fence()
        assert fence["ops"] == [op], fence
        assert fence["attempts"] == [attempt_entry(op, "B")], fence
        assert fence["epoch"] == 2, fence  # A's take, then B's bump; A bumped nothing
    finally:
        driver.close()
        rig.cleanup()
