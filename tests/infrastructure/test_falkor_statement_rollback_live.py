"""Live FalkorDBLite checks that every allowlisted statement rejection rolls the command back.

``is_statement_rejected`` in ``falkor_atomic`` allowlists the FalkorDB ``ResponseError`` texts that
prove the whole command was rolled back, and the decay-delete saga leans on that proof to close a
failed row FAILED instead of leaving it PREPARED. So each listed text gets its own live test: ONE
command writes and then fails, and the graph is read back to show nothing was kept. The saga tests
below run the same proof end to end through ``DeleteCoordinator``: a delete that dies after its
bridge writes leaves no bridge and keeps the doomed node, and the journal row is FAILED for an
allowlisted rejection but stays PREPARED, still holding its participant locks, for anything else.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_atomic import is_statement_rejected
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.delete_coordinator import DeleteCoordinator

pytestmark = pytest.mark.online

_OLD = "2024-01-01T00:00:00Z"
_NS = "default"
_RECENCY = "2024-06-01T00:00:00Z"
_GATE = {"min_days": 90.0, "max_edge_count": 3, "max_sharpness": 0.1}

#: Seconds to wait for an asynchronously built constraint to report OPERATIONAL.
_CONSTRAINT_WAIT_S = 10.0


@pytest.fixture
def falkor_repo(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "x.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def journal(tmp_path: Path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _response_error() -> type[Exception]:
    """``redis.exceptions.ResponseError``: how FalkorDB surfaces a rejected statement."""
    return pytest.importorskip("redis.exceptions").ResponseError


def _seed(repo: Any, **props: Any) -> str:
    uid = str(uuid4())
    base = {
        "uuid": uid, "name": "n", "group_id": _NS, "namespace": _NS, "scope": "PERSISTENT",
        "freshness": "ACTIVE", "content": "the body", "summary": "s", "type": "SEMANTIC",
        "edge_count": 0, "sharpness": 0.05, "last_accessed": _OLD, "created_at": _OLD,
    }
    repo.execute("CREATE (n:Entity) SET n = $p", params={"p": {**base, **props}})
    return uid


def _link_via(execute: Any, src: str, dst: str) -> None:
    execute(
        "MATCH (a:Entity {uuid:$a}), (b:Entity {uuid:$b}) "
        "CREATE (a)-[:RELATES_TO {weight: 0.5}]->(b)",
        params={"a": src, "b": dst},
    )


def _link(repo: Any, src: str, dst: str) -> None:
    _link_via(repo.execute, src, dst)


def _seed_node_with_peers(repo: Any, peers: int) -> tuple[str, list[str]]:
    node = _seed(repo, freshness="COMPRESSED")
    ids = [_seed(repo) for _ in range(peers)]
    for peer in ids:
        _link(repo, node, peer)
    return node, ids


def _exists(repo: Any, uid: str) -> bool:
    rows = repo.execute(
        "MATCH (e:Entity {uuid:$u}) RETURN count(e) AS c", params={"u": uid}
    )
    return int(rows[0]["c"]) > 0


def _out_peers(repo: Any, node: str) -> list[str]:
    rows = repo.execute(
        "MATCH (n:Entity {uuid:$n})-[r:RELATES_TO]->(p:Entity) RETURN p.uuid AS uuid",
        params={"n": node},
    )
    return [str(row["uuid"]) for row in rows]


def _bridge_uuids(repo: Any, node: str) -> list[str]:
    rows = repo.execute(
        "MATCH ()-[r:RELATES_TO {bridged_from: $n}]->() RETURN r.uuid AS uuid",
        params={"n": node},
    )
    return [str(row["uuid"]) for row in rows]


def _edges_between(repo: Any, a: str, b: str) -> int:
    rows = repo.execute(
        "MATCH (:Entity {uuid:$a})-[r:RELATES_TO]-(:Entity {uuid:$b}) RETURN count(r) AS c",
        params={"a": a, "b": b},
    )
    return int(rows[0]["c"])


def _intercept_delete(
    repo: Any, monkeypatch: pytest.MonkeyPatch, act: Callable[[Any, str], str]
) -> list[bool]:
    """Act once on the first query carrying DETACH DELETE; everything runs on the original."""
    real = repo.execute
    fired: list[bool] = []

    def wrapper(
        query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        if not fired and "DETACH DELETE" in query:
            fired.append(True)
            query = act(real, query)
        return real(query, params, **kwargs)

    monkeypatch.setattr(repo, "execute", wrapper)
    return fired


def _locks(journal: GraphOperationsJournal, op_id: str) -> set[str]:
    with sqlite3.connect(journal.db_path) as conn:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
            )
        }


# --------------------------------------------------------------------------- part 1: rejections
#
# Every case runs ONE command that first writes (a new Probe node, plus a SET on a pre-existing
# Marker node) and then fails. After the expected rejection the graph is read back: no Probe
# survived and the Marker's property is still its old value.

_MARKER = "CREATE (:Marker {k: 'm', touched: 'before'})"
_WRITE_FIRST = "CREATE (p:Probe {z: 0}) WITH p MATCH (m:Marker {k: 'm'}) "


def _no_preparation(_repo: Any) -> None:
    """Nothing to prepare beyond the Marker the test seeds."""


def _install_constraint(repo: Any, kind: str, label: str, prop: str) -> None:
    """Create one native FalkorDB constraint and wait until the server reports it OPERATIONAL.

    Constraints are server DDL, not Cypher, so they go to the client directly (the same
    ``GRAPH.CONSTRAINT`` mechanism the Falkor backend's schema activation uses). A UNIQUE
    constraint needs its supporting index first.
    """
    if kind == "UNIQUE":
        repo.execute(f"CREATE INDEX FOR (n:{label}) ON (n.{prop})")
    repo._get_db().client.execute_command(
        "GRAPH.CONSTRAINT", "CREATE", repo.database, kind, "NODE", label, "PROPERTIES", 1, prop
    )
    deadline = time.monotonic() + _CONSTRAINT_WAIT_S
    while time.monotonic() < deadline:
        if _constraint_operational(repo, kind, label):
            return
        time.sleep(0.02)
    raise AssertionError(f"the {kind} constraint on {label}.{prop} never became OPERATIONAL")


def _constraint_operational(repo: Any, kind: str, label: str) -> bool:
    rows = repo.execute("CALL db.constraints()")
    return any(
        row.get("type") == kind and row.get("label") == label
        and row.get("status") == "OPERATIONAL"
        for row in rows or []
    )


def _prepare_unique(repo: Any) -> None:
    _install_constraint(repo, "UNIQUE", "ProbeUnique", "k")
    repo.execute("CREATE (:ProbeUnique {k: 'dup'})")


def _prepare_mandatory(repo: Any) -> None:
    _install_constraint(repo, "MANDATORY", "ProbeMandatory", "m")


@dataclass(frozen=True)
class _Rejection:
    """One allowlisted server text, the command that triggers it, and its graph preparation."""

    query: str
    expected: str
    prepare: Callable[[Any], None] = field(default=_no_preparation)


_REJECTIONS: dict[str, _Rejection] = {
    "syntax_error": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN 1 NOPE",
        expected="Unexpected clause following RETURN, errCtx: ",
    ),
    "syntax_error_keyword": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETRUN 1",
        expected="Invalid input 'RETRUN': expected",
    ),
    "unknown_function": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN nosuch()",
        expected="Unknown function 'nosuch'",
    ),
    "undefined_variable": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN zz",
        expected="'zz' not defined",
    ),
    "missing_parameters": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN $p",
        expected="Parameter p not found",
    ),
    "unique_constraint_violation": _Rejection(
        query=_WRITE_FIRST
        + "SET m.touched = 'after' WITH 1 AS w CREATE (:ProbeUnique {k: 'dup'})",
        expected="unique constraint violation on node of type ProbeUnique",
        prepare=_prepare_unique,
    ),
    "mandatory_constraint_violation": _Rejection(
        query=_WRITE_FIRST
        + "SET m.touched = 'after' WITH 1 AS w CREATE (:ProbeMandatory {z: 1})",
        expected="mandatory constraint violation: node with label ProbeMandatory missing property m",
        prepare=_prepare_mandatory,
    ),
    "range_step_zero": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN size(range(0, 0, p.z))",
        expected="ArgumentError: step argument to range() can't be 0",
    ),
    "type_mismatch": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN toUpper(p.z)",
        expected="Type mismatch: expected String or Null but was Integer",
    ),
    "division_by_zero": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' RETURN 1 / p.z",
        expected="Division by zero",
    ),
    "non_primitive_property_value": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after', p.v = {a: 1}",
        expected="Property values can only be of primitive types or arrays of primitive types",
    ),
    "merge_null_property": _Rejection(
        query=_WRITE_FIRST + "SET m.touched = 'after' WITH 1 AS w MERGE (:Probe {k: null})",
        expected="Cannot merge node using null property value for key 'k'",
    ),
}


def _count(repo: Any, label: str) -> int:
    rows = repo.execute(f"MATCH (n:{label}) RETURN count(n) AS c")
    return int(rows[0]["c"])


def _marker_touched(repo: Any) -> str:
    rows = repo.execute("MATCH (m:Marker {k: 'm'}) RETURN m.touched AS touched")
    return str(rows[0]["touched"]) if rows else ""


@pytest.mark.parametrize("case", sorted(_REJECTIONS))
def test_a_rejected_statement_rolls_back_the_writes_of_the_same_command(
    falkor_repo: Any, case: str
) -> None:
    """The write before the failure is rolled back and the allowlist recognises the rejection."""
    rejection = _REJECTIONS[case]
    falkor_repo.execute(_MARKER)
    rejection.prepare(falkor_repo)

    with pytest.raises(_response_error()) as caught:
        falkor_repo.execute(rejection.query)

    error = caught.value
    assert rejection.expected in str(error)
    assert is_statement_rejected(error) is True
    assert _count(falkor_repo, "Probe") == 0
    assert _marker_touched(falkor_repo) == "before"


# --------------------------------------------------------------------------- part 2: the saga
def _candidate(node: str) -> dict[str, Any]:
    """The selection row the decay sweep hands the coordinator for a doomed COMPRESSED node."""
    return {
        "uuid": node, "type": "SEMANTIC", "scope": "PERSISTENT", "freshness": "COMPRESSED",
        "sharpness": 0.05, "edge_count": 0, "last_accessed_days_ago": 400.0,
        "recency": _RECENCY, "user_flagged": False,
    }


def _coordinator(falkor_repo: Any, journal: GraphOperationsJournal) -> DeleteCoordinator:
    return DeleteCoordinator(graph_adapter=MemoryGraphAdapter(neo4j=falkor_repo), journal=journal)


def _division_by_zero(_real: Any, query: str) -> str:
    """Fail the delete step after the bridge write, inside the one composed command."""
    return query.replace(
        "DETACH DELETE n", "WITH n, 1 / n.edge_count AS boom DETACH DELETE n"
    )


def test_a_rolled_back_decay_delete_closes_the_row_failed_and_keeps_the_node(
    falkor_repo: Any, journal: GraphOperationsJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowlisted rejection proves the rollback: no bridge, node intact, row FAILED, locks free."""
    node, [p1, p2] = _seed_node_with_peers(falkor_repo, 2)
    fired = _intercept_delete(falkor_repo, monkeypatch, _division_by_zero)

    with pytest.raises(_response_error(), match="Division by zero"):
        _coordinator(falkor_repo, journal).delete_decayed_node(
            node, candidate=_candidate(node), **_GATE
        )

    assert fired
    assert _bridge_uuids(falkor_repo, node) == []
    assert _edges_between(falkor_repo, p1, p2) == 0
    assert _exists(falkor_repo, node)
    assert sorted(_out_peers(falkor_repo, node)) == sorted([p1, p2])
    [row] = journal.list_by_state("FAILED")
    assert row["operation_kind"] == "DECAY_DELETE"
    assert "rolled back by the server" in str(row["last_error"])
    assert _locks(journal, str(row["op_id"])) == set()
    assert journal.list_by_state("PREPARED") == []


def test_an_unlisted_server_error_leaves_the_row_prepared_and_still_locked(
    falkor_repo: Any, journal: GraphOperationsJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrecognised rejection proves nothing, so the row keeps its claim and its fences."""
    node, _peers = _seed_node_with_peers(falkor_repo, 2)
    response_error = _response_error()

    def raise_unlisted(_real: Any, _query: str) -> str:
        raise response_error("some other server error")

    fired = _intercept_delete(falkor_repo, monkeypatch, raise_unlisted)

    with pytest.raises(response_error, match="some other server error"):
        _coordinator(falkor_repo, journal).delete_decayed_node(
            node, candidate=_candidate(node), **_GATE
        )

    assert fired
    assert _bridge_uuids(falkor_repo, node) == []
    assert _exists(falkor_repo, node)
    assert journal.list_by_state("FAILED") == []
    [row] = journal.list_by_state("PREPARED")
    assert row["state"] == "PREPARED"
    assert _locks(journal, str(row["op_id"])) == {node}


# --------------------------------------------------------------------------- part 3: limits and kills
#
# The per-command limit is server state, so it has to hold after the snapshot is closed and
# reopened. The kill case proves a killed write is absent in full: only what was saved before
# the server died comes back.

#: Rows in one slow CREATE: far more than a short limit, and long enough to kill mid-flight.
_SLOW_ROWS = 2_000_000
#: Time limit for the slow write, well under its runtime.
_SLOW_LIMIT_S = 0.2
#: Time given to the killed write to reach the server before the server is stopped.
_KILL_SETTLE_S = 0.2
#: Bound on the killed thread reporting its own connection error.
_KILL_JOIN_S = 20.0


def _slow_create(label: str) -> str:
    """One command creating ``_SLOW_ROWS`` nodes of ``label``, each carrying a property."""
    return f"UNWIND range(1, {_SLOW_ROWS}) AS i CREATE (:{label} {{i: i}})"


def _connection_error() -> type[Exception]:
    """``redis.exceptions.ConnectionError``: how a killed server surfaces on the socket."""
    return pytest.importorskip("redis.exceptions").ConnectionError


def test_a_write_time_limit_still_applies_after_the_store_is_closed_and_reopened(
    tmp_path: Path,
) -> None:
    """The limit outlives a close and reopen, and the stopped write leaves no node behind."""
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "limit.rdb"
    repo = FalkorLiteRepository(path)
    try:
        repo.execute("CREATE (:Seeded {k: 1})")
    finally:
        repo.close()

    reopened = FalkorLiteRepository(path)
    try:
        assert _count(reopened, "Seeded") == 1
        with pytest.raises(_response_error(), match=r"(?i)timed out"):
            reopened.execute(_slow_create("Slow"), timeout_s=_SLOW_LIMIT_S)
        assert _count(reopened, "Slow") == 0
        reopened.execute("CREATE (:AfterLimit {k: 1})")
        assert _count(reopened, "AfterLimit") == 1
    finally:
        reopened.close()


def test_killing_the_embedded_server_mid_write_leaves_the_killed_write_absent(
    tmp_path: Path,
) -> None:
    """Reopening after the kill shows the saved baseline and none of the killed write's nodes."""
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "kill.rdb"
    repo = FalkorLiteRepository(path)
    try:
        repo.execute("CREATE (:Baseline {k: 'b'})")
        repo.persist_snapshot()
        # This test's own client reports the server pid; no process is looked up by name.
        pid = repo._get_db().client.pid
        assert isinstance(pid, int) and pid > 0
        assert pid != os.getpid()

        connection_error = _connection_error()
        errors: list[Exception] = []

        def killed_write() -> None:
            try:
                repo.execute(_slow_create("Killed"))
            except connection_error as exc:
                errors.append(exc)

        thread = threading.Thread(target=killed_write, daemon=True)
        thread.start()
        time.sleep(_KILL_SETTLE_S)
        assert thread.is_alive()
        os.kill(pid, signal.SIGKILL)
        thread.join(_KILL_JOIN_S)
        assert not thread.is_alive()
        assert errors
    finally:
        with contextlib.suppress(Exception):
            # save() cannot reach the killed server; force still releases the file lock.
            repo.close(force=True)

    reopened = FalkorLiteRepository(path)
    try:
        assert _count(reopened, "Baseline") == 1
        assert _count(reopened, "Killed") == 0
    finally:
        reopened.close()
