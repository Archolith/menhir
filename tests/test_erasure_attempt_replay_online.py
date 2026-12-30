"""Online replay of a failed or replaced erase attempt (ADR 0028 decision 6), both engines.

C1, C3 and C4 of the step's counterexamples against a real fence, real checked deletes and a
per-test SQLite journal. Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test
``FalkorLiteRepository``.
"""

from __future__ import annotations

import contextvars
import sqlite3
import time
import uuid as uuidlib
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import ErasureAttemptLostError, ErasureFenceRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_backend import SagaOwnershipRevoked
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.saga_revocation import REVOCATION
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_coordinator
from menhir.services import saga_writer_heartbeat as heartbeat
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.saga_operator import ERASURE_KIND, complete_erasure
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from tests.erasure_retry_claim import claim_for_retry

SHAPES = ["memory", "namespace"]


class _Interposed:
    """The real adapter, with one callable run just before or just after the next delete."""

    def __init__(self, inner: MemoryGraphAdapter) -> None:
        self._inner = inner
        self.before_delete: Callable[[], None] | None = None
        self.after_delete: Callable[[], None] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _interpose(self, name: str) -> None:
        hook = getattr(self, name)
        setattr(self, name, None)
        if hook is not None:
            hook()

    def delete_namespace(self, *args: Any, **kwargs: Any) -> Any:
        self._interpose("before_delete")
        result = self._inner.delete_namespace(*args, **kwargs)
        self._interpose("after_delete")
        return result

    def delete_memory_detailed(self, *args: Any, **kwargs: Any) -> Any:
        self._interpose("before_delete")
        result = self._inner.delete_memory_detailed(*args, **kwargs)
        self._interpose("after_delete")
        return result


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.tag = f"replay-{uuidlib.uuid4().hex[:8]}"
        self.ns = f"{self.tag}-ns"
        self.target = f"{self.tag}-target"
        self.adapter = _Interposed(MemoryGraphAdapter(neo4j=repo))
        db = tmp_path / "replay.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=db)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=ErasureSubjectStore(db_path=db),
        )
        self.adapter.create_pending_episode(
            episode_uuid=self.target,
            name=f"anchor-{self.target}",
            content=f"content of {self.target}",
            session_id=f"{self.tag}-session",
            user_id="replay-user",
            source="claude-code",
            source_confidence=0.5,
            namespace=self.ns,
        )
        self.op_id = ""

    def erase(self, shape: str) -> dict[str, Any]:
        if shape == "memory":
            return self.coord.erase_memory(self.target)
        return self.coord.erase_namespace(self.ns)

    def row(self) -> dict[str, Any]:
        row = self.journal.get(self.op_id)
        assert row is not None
        return row

    def replay(self, token: str | None = None) -> str:
        claim_for_retry(self.journal)
        row = self.row()
        return self.coord.replay_prepared_row(row, owner_token=token or row["owner_token"])[0]

    def crash(self, shape: str, when: str = "before_delete") -> None:
        """A first attempt that fails just before or just after its delete."""

        def fail() -> None:
            raise RuntimeError("injected")

        setattr(self.adapter, when, fail)
        with pytest.raises(RuntimeError, match="injected"):
            self.erase(shape)
        [(self.op_id,)] = self.sql("SELECT op_id FROM graph_operations")

    def sql(self, query: str, *params: Any) -> list[tuple]:
        with closing(sqlite3.connect(self.journal.db_path)) as conn, conn:
            return conn.execute(query, params).fetchall()

    def listed(self) -> bool:
        rows = self.repo.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE $op IN coalesce(f.erasing_ops, []) "
            "RETURN count(f) AS n",
            params={"op": self.op_id},
        )
        return int(rows[0]["n"]) > 0

    def exists(self, node_uuid: str) -> bool:
        """False once erased: a queued memory's node stays as a tombstone without its content."""
        rows = self.repo.execute(
            "MATCH (n) WHERE (n.uuid = $u OR n.turn_id = $u) "
            "AND NOT (n['erased_at'] IS NOT NULL AND n.content IS NULL) RETURN count(n) AS n",
            params={"u": node_uuid},
        )
        return int(rows[0]["n"]) > 0

    def add_unlisted(self, label: str) -> str:
        """A node from a writer that does not ask the fence, added after the listing."""
        node_uuid = f"{self.tag}-late"
        # A turn has no uuid or group_id; the second delete of a namespace erase matches it.
        properties = (
            "turn_id: $u, namespace: $ns"
            if label == "TurnEvidence"
            else "uuid: $u, name: $u, group_id: $ns, namespace: $ns"
        )
        self.repo.execute(
            f"CREATE (:{label} {{{properties}}})",
            params={"u": node_uuid, "ns": self.ns},
        )
        return node_uuid

    def cleanup(self) -> None:
        self.repo.execute(
            "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.group_id = $ns OR n.namespace = $ns "
            "OR n.namespace_key = $ns DETACH DELETE n",
            params={"tag": self.tag, "ns": self.ns},
        )


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path):
    if request.param == "neo4j":
        built = _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path)
        try:
            yield built
        finally:
            built.cleanup()
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "replay.rdb", database="menhir_replay_test")
    built = _Rig(repo, tmp_path)
    try:
        yield built
    finally:
        try:
            built.cleanup()
        finally:
            repo.close(force=True)


@pytest.mark.online
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("when", ["before_delete", "after_delete"])
def test_c3_a_failed_first_attempt_stays_closed_and_the_retry_finishes(rig, shape, when) -> None:
    rig.crash(shape, when)
    assert rig.listed()
    assert rig.exists(rig.target) is (when == "before_delete")
    assert rig.row()["state"] == "PREPARED"

    assert rig.replay() == "REPLAYED"

    assert not rig.listed() and not rig.exists(rig.target)
    assert rig.row()["state"] == "COMMITTED"


@pytest.mark.online
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("b_finishes", [False, True])
def test_c1_a_replaced_attempt_has_no_effect(rig, shape, b_finishes) -> None:
    """A is paused before its delete; B takes the row and the fence, then fails or finishes."""
    token = oo.new_claim_token()
    after_b: dict[str, Any] = {}

    def run_b() -> None:
        [(rig.op_id,)] = rig.sql("SELECT op_id FROM graph_operations")
        rig.sql("UPDATE graph_operations SET owner_token = ? WHERE op_id = ?", token, rig.op_id)
        if not b_finishes:

            def fail() -> None:
                raise RuntimeError("b stops here")

            rig.adapter.before_delete = fail
            with pytest.raises(RuntimeError, match="b stops here"):
                rig.replay(token)
        else:
            assert rig.replay(token) == "REPLAYED"
        after_b.update(listed=rig.listed(), row=rig.row())

    rig.adapter.before_delete = run_b
    with pytest.raises((ErasureAttemptLostError, SagaOwnershipLost)):
        rig.erase(shape)

    assert after_b["listed"] is (not b_finishes)
    assert rig.listed() is after_b["listed"]  # A neither opened nor closed B's fence
    assert rig.exists(rig.target) is (not b_finishes)
    assert rig.row()["state"] == after_b["row"]["state"]
    assert rig.row()["last_error"] == after_b["row"]["last_error"]


_REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"


def _finish_as_b(rig: _Rig) -> dict[str, Any]:
    """A second process takes A's row as if A were dead, and finishes the erase.

    In an empty context: B must not inherit the check that stops A once A's claim is lost.
    """
    return contextvars.Context().run(_take_and_finish, rig)


def _take_and_finish(rig: _Rig) -> dict[str, Any]:
    [(rig.op_id,)] = rig.sql("SELECT op_id FROM graph_operations")
    rig.sql(
        "UPDATE graph_operations SET owner_token = ?, "
        "owner_lease_expires_at = '2000-01-01T00:00:00+00:00'",
        _REMOTE,
    )
    assert rig.journal.attest_owner_death(
        rig.op_id, attested_by="test", expected_owner_token=_REMOTE
    )
    token = oo.new_claim_token()
    assert rig.journal.claim_abandoned_operation(rig.op_id, owner_token=token)
    assert rig.coord.replay_prepared_row(rig.row(), owner_token=token)[0] == "REPLAYED"
    assert rig.row()["state"] == "COMMITTED"
    return rig.row()


@pytest.mark.online
@pytest.mark.parametrize("shape", SHAPES)
def test_a_noticed_revocation_stops_the_replaced_attempt_at_the_release(
    rig, monkeypatch, shape
) -> None:
    """B finishes after A's graph step is recorded, and A's heartbeat sees the loss."""
    monkeypatch.setattr(heartbeat, "_RENEW_DIVISOR", 1e9)  # renew every second
    real = GraphOperationsJournal.record_graph_step_finished
    after_b: dict[str, Any] = {}

    def record_then_replace(self: Any, op_id: str, **kwargs: Any) -> Any:
        done = real(self, op_id, **kwargs)
        if not after_b:
            after_b["row"] = None  # B records too: enter once
            after_b["row"] = _finish_as_b(rig)
            may_continue = REVOCATION.get()  # A's own check; its heartbeat turns it false
            deadline = time.monotonic() + 20
            while may_continue():
                assert time.monotonic() < deadline, "A's heartbeat never saw the loss"
                time.sleep(0.05)
        return done

    monkeypatch.setattr(
        GraphOperationsJournal, "record_graph_step_finished", record_then_replace
    )

    with pytest.raises(SagaOwnershipRevoked):
        rig.erase(shape)

    row = rig.row()
    assert (row["state"], row["last_error"]) == ("COMMITTED", after_b["row"]["last_error"])
    assert not rig.listed() and not rig.exists(rig.target)


@pytest.mark.online
@pytest.mark.parametrize("shape", SHAPES)
def test_an_attempt_replaced_before_its_purge_leaves_the_finished_row(
    rig, monkeypatch, shape
) -> None:
    """B finishes after A released the fence, before A's purge transaction."""
    real = ErasureCoordinator._read_graph_step_record
    after_b: dict[str, Any] = {}

    def replace_then_read(self: Any, op_id: str) -> Any:
        if not after_b:
            after_b["row"] = None
            after_b["row"] = _finish_as_b(rig)
        return real(self, op_id)

    monkeypatch.setattr(ErasureCoordinator, "_read_graph_step_record", replace_then_read)

    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)

    row = rig.row()
    assert (row["state"], row["last_error"]) == ("COMMITTED", after_b["row"]["last_error"])
    assert not rig.listed() and not rig.exists(rig.target)


@pytest.mark.online
def test_a_replay_of_a_recorded_memory_erase_leaves_the_open_fence_alone(
    rig, monkeypatch
) -> None:
    """The queued memory stays as a tombstone, which a repeated delete would still match."""

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("purge failed")

    with monkeypatch.context() as patched:
        patched.setattr(erasure_coordinator, "purge_content", fail)
        with pytest.raises(RuntimeError, match="purge failed"):
            rig.erase("memory")
    [(rig.op_id,)] = rig.sql("SELECT op_id FROM graph_operations")
    assert rig.row()["erasure_graph_step"] is not None and not rig.listed()
    [tombstone] = rig.repo.execute(
        "MATCH (n) WHERE n.uuid = $u "
        "RETURN n['erased_at'] IS NOT NULL AS erased, n.content IS NULL AS blank",
        params={"u": rig.target},
    )
    assert tombstone["erased"] and tombstone["blank"]

    deletes: list[bool] = []
    takes: list[str] = []
    rig.adapter.before_delete = lambda: deletes.append(True)
    for name in ("seal_memory", "take_attempt_for_memory_replay"):
        monkeypatch.setattr(
            ErasureFenceRepository, name, lambda *_a, _name=name, **_k: takes.append(_name)
        )

    assert rig.replay() == "REPLAYED"

    assert deletes == [] and takes == []  # neither deleted again nor closed the fence
    assert not rig.listed() and rig.row()["state"] == "COMMITTED"


@pytest.mark.online
@pytest.mark.parametrize("label", ["Episodic", "Entity", "TurnEvidence"])
def test_c4_a_node_added_after_the_listing_is_never_deleted_by_a_retry(rig, label) -> None:
    rig.crash("namespace")
    late = rig.add_unlisted(label)

    assert rig.replay() == "DRIFTED"

    assert rig.exists(late) and rig.exists(rig.target)
    assert rig.listed()
    assert rig.row()["state"] == "NEEDS_REVIEW"

    finished = complete_erasure(
        rig.journal, {ERASURE_KIND: rig.coord}, rig.op_id, by="test", apply=True
    )

    assert finished["ok"] is False
    assert rig.exists(late) and rig.exists(rig.target)
    assert rig.listed()
