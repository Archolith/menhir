"""Two Graphiti copies of one erased memory: the copy that loses the link is erased too (#883).

The queue node links one copy. When a worker and the sweep each hold a different one, the loser
used to keep the erased text for good. Both engines; the graphs start empty and are thrown away.

Every test runs with the copies as Graphiti wrote them and again after a startup has stamped them,
as the first start on an older graph does (#1823).
"""

from __future__ import annotations

import uuid as uuidlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor_instant import encode_instant
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.schema import _node_defaults_queries
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_compensation import (
    compensate_erased_enrichment,
    sweep_erased_twin_compensations,
)
from menhir.services.erasure_coordinator import ErasureCoordinator
from tests._falkor_indexes import build_installed_indexes

pytestmark = [pytest.mark.online]

SECRET = "The leftover probe's favourite colour is teal-8831"


def _ago(hours: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="microseconds")


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path, *, native_dates: bool, stamped: bool) -> None:
        self.repo = repo
        self.native_dates = native_dates
        self.stamped = stamped
        self.time = "datetime({})" if native_dates else "{}"
        self.ns = f"copies-{uuidlib.uuid4().hex[:8]}"
        self.queue = str(uuidlib.uuid4())
        self.name = f"episode-session-{self.queue}"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        db = tmp_path / "copies.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=GraphOperationsJournal(db_path=db),
            subjects=ErasureSubjectStore(db_path=db),
        )

    def seed_queue(self, *, erased: bool = True) -> None:
        self.repo.execute(
            f"""
            CREATE (n:Episodic {{uuid: $u, namespace: $ns, group_id: $ns, name: $name, content: '',
                                 processing_state: $state,
                                 processing_started_at: {self.time.format("$started")}}})
            """,
            params={
                "u": self.queue, "ns": self.ns, "name": self.name, "started": _ago(3),
                "state": "FAILED" if erased else "READY",
            },
        )
        if erased:
            self.repo.execute(
                "MATCH (n:Episodic {uuid: $u}) SET n.processing_substage = 'deleted_by_user', "
                f"n.erased_at = {self.time.format('$at')}",
                params={"u": self.queue, "at": _ago(2)},
            )

    def seed_copy(self) -> str:
        """A Graphiti copy with an entity only it mentions."""
        copy = str(uuidlib.uuid4())
        self.repo.execute(
            f"""
            CREATE (t:Episodic {{uuid: $u, group_id: $ns, name: $name, content: $text,
                                 created_at: {self.time.format("$at")},
                                 valid_at: {self.time.format("$at")}}})
            CREATE (e:Entity {{uuid: $e, group_id: $ns, name: 'probe', summary: $text}})
            CREATE (t)-[:MENTIONS {{uuid: $m, group_id: $ns}}]->(e)
            """,
            params={
                "u": copy, "e": f"{copy}-entity", "m": f"{copy}-mention", "ns": self.ns,
                "name": self.name, "text": SECRET, "at": _ago(1),
            },
        )
        if self.stamped:
            self.stamp()
        return copy

    def stamp(self) -> None:
        """Run the startup backfill, which gives every unstamped node its queue defaults."""
        if self.native_dates:
            queries, params = _node_defaults_queries(), {}
        else:
            queries = _node_defaults_queries(now_expression="$schema_now")
            params = {"schema_now": encode_instant(datetime.now(timezone.utc))}
        for query in queries:
            self.repo.execute(query, params=params)

    def left(self) -> int:
        """Nodes that still hold the erased text."""
        rows = self.repo.execute(
            "MATCH (n) WHERE n.content = $t OR n.summary = $t RETURN count(n) AS c",
            params={"t": SECRET},
        )
        return int(rows[0]["c"])

    def queue_state(self) -> dict[str, Any]:
        rows = self.repo.execute(
            "MATCH (n:Episodic {uuid: $u}) RETURN n.erasure_compensation_checked AS checked, "
            "n.erasure_compensation_pending AS pending",
            params={"u": self.queue},
        )
        return dict(rows[0]) if rows else {"checked": None, "pending": None}

    def worker(self, copy: str, *, coordinator: Any = None) -> dict:
        return compensate_erased_enrichment(
            self.adapter, self.queue, copy, coordinator_factory=lambda _: coordinator or self.coord
        )

    def sweep(self, adapter: Any = None) -> dict:
        return sweep_erased_twin_compensations(
            adapter or self.adapter, coordinator_factory=lambda _: self.coord
        )


@pytest.fixture(params=["neo4j", "neo4j-stamped", "falkor", "falkor-stamped"])
def rig(request, tmp_path):
    engine, _, stamped = request.param.partition("-")
    if engine == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        yield _Rig(repo, tmp_path, native_dates=True, stamped=bool(stamped))
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "copies.rdb", database="menhir_copies_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path, native_dates=False, stamped=bool(stamped))
    finally:
        repo.close(force=True)


class _WorkerWinsAfterMatch:
    """The sweep matches a copy, then a worker links another one before the sweep can link."""

    def __init__(self, rig: _Rig) -> None:
        self._rig = rig

    def __getattr__(self, name: str) -> Any:
        return getattr(self._rig.adapter, name)

    def find_unlinked_erased_twin(self, episode_uuid: str) -> dict:
        found = self._rig.adapter.find_unlinked_erased_twin(episode_uuid)
        assert "match" in found
        assert self._rig.adapter.link_erased_twin(episode_uuid, self._rig.seed_copy())
        return found


class _Refusing:
    def erase_memory(self, _uuid: str, *, include_owner: bool = True) -> dict:
        return {"reason": "prepare_failed"}


class _Crashing:
    def erase_memory(self, _uuid: str, *, include_owner: bool = True) -> dict:
        raise KeyboardInterrupt


def test_sweep_loses_the_link_to_a_worker(rig: _Rig) -> None:
    rig.seed_queue()
    rig.seed_copy()

    counts = rig.sweep(_WorkerWinsAfterMatch(rig))
    assert counts["errors"] == 0 and counts["ambiguous"] == 0

    assert rig.sweep()["errors"] == 0  # the worker's own copy, still pending
    assert rig.left() == 0
    assert rig.queue_state()["pending"] is None


def test_worker_loses_the_link_to_the_sweep(rig: _Rig) -> None:
    rig.seed_queue()
    first = rig.seed_copy()
    assert rig.adapter.link_erased_twin(rig.queue, first)
    late = rig.seed_copy()

    assert rig.worker(late) == {"linked": False, "erased": True}

    assert rig.sweep()["errors"] == 0
    assert rig.left() == 0


def test_failed_erase_of_the_losing_copy_is_retried(rig: _Rig) -> None:
    rig.seed_queue()
    assert rig.adapter.link_erased_twin(rig.queue, rig.seed_copy())
    assert rig.worker(rig.seed_copy(), coordinator=_Refusing()) == {"error": "RuntimeError"}

    assert rig.sweep()["errors"] == 0

    assert rig.left() == 0
    assert rig.adapter.list_erasure_leftovers(10) == []
    assert rig.sweep()["retried"] == 0


@pytest.mark.parametrize("linked", [False, True])
def test_crash_after_marking_is_finished_by_the_sweep(rig: _Rig, linked: bool) -> None:
    rig.seed_queue()
    copy = rig.seed_copy()
    if linked:
        with pytest.raises(KeyboardInterrupt):
            rig.worker(copy, coordinator=_Crashing())
        assert rig.queue_state()["pending"] is True
    else:
        assert rig.adapter.mark_erasure_leftover(rig.queue, copy, require_name_proof=False)

    assert rig.sweep()["errors"] == 0

    assert rig.left() == 0
    assert rig.queue_state()["pending"] is None
    assert rig.adapter.list_erasure_leftovers(10) == []
    assert rig.sweep()["retried"] == 0


def test_linked_copy_waits_for_its_queue_node_when_that_erase_fails(rig: _Rig) -> None:
    rig.seed_queue()
    assert rig.worker(rig.seed_copy(), coordinator=_Refusing()) == {"error": "RuntimeError"}

    class _RefusesQueueNode:
        def erase_memory(self, uuid: str, *, include_owner: bool = True) -> dict:
            return (_Refusing() if uuid == rig.queue else rig.coord).erase_memory(
                uuid, include_owner=include_owner
            )

    failed = sweep_erased_twin_compensations(
        rig.adapter, coordinator_factory=lambda _: _RefusesQueueNode()
    )
    assert failed["errors"] == 1 and failed["retried"] == 0
    assert rig.left() == 2

    assert rig.sweep()["errors"] == 0
    assert rig.left() == 0
    assert rig.queue_state()["pending"] is None
    assert rig.sweep()["errors"] == 0


def test_marked_copy_that_a_live_memory_links_is_kept(rig: _Rig) -> None:
    rig.seed_queue()
    copy = rig.seed_copy()
    assert rig.adapter.mark_erasure_leftover(rig.queue, copy, require_name_proof=False)
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $ns, processing_state: 'READY', "
        "resolved_episode_uuid: $copy})",
        params={"u": f"{rig.queue}-live", "ns": rig.ns, "copy": copy},
    )

    assert rig.adapter.list_erasure_leftovers(10) == []
    assert rig.sweep()["retried"] == 0
    assert rig.left() == 2


def test_conflicting_copy_with_an_unproven_name_is_kept(rig: _Rig) -> None:
    rig.name = "a name two memories may share"
    rig.seed_queue()
    rig.seed_copy()

    counts = rig.sweep(_WorkerWinsAfterMatch(rig))

    assert counts["ambiguous"] == 1 and counts["compensated"] == 0
    assert rig.queue_state()["checked"] == "link_conflict"
    assert rig.adapter.list_erasure_leftovers(10) == []


def test_copy_is_marked_only_for_an_erased_memory_that_owns_it(rig: _Rig) -> None:
    rig.seed_queue(erased=False)
    copy = rig.seed_copy()
    assert not rig.adapter.mark_erasure_leftover(rig.queue, copy, require_name_proof=False)
    assert rig.worker(copy) == {"linked": False, "erased": False}

    rig.repo.execute(
        "MATCH (n:Episodic {uuid: $u}) SET n.processing_substage = 'deleted_by_user'",
        params={"u": rig.queue},
    )
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $u, group_id: $ns, processing_state: 'READY', "
        "resolved_episode_uuid: $copy})",
        params={"u": f"{rig.queue}-other", "ns": rig.ns, "copy": copy},
    )
    assert not rig.adapter.mark_erasure_leftover(rig.queue, copy, require_name_proof=False)
    assert rig.left() == 2
