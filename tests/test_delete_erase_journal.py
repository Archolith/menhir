"""Erase check on the journaled delete kinds: no erased text is ever journaled.

Offline. A real journal over a fake graph adapter; only the graph is faked. The three delete kinds
snapshot the nodes they destroy, so PREPARE refuses a row an erase covers (ADR 0028).
"""

from __future__ import annotations

import sqlite3

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.delete_coordinator import ERASE_COVERS_TARGETS, DeleteCoordinator

pytestmark = pytest.mark.unit

SECRET = "the erased sentence"


@pytest.fixture()
def journal(tmp_path) -> GraphOperationsJournal:
    j = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    j._ensure_ready()
    return j


@pytest.fixture()
def subjects(journal) -> ErasureSubjectStore:
    return ErasureSubjectStore(journal.db_path)


class _Adapter:
    """An in-memory graph whose nodes persist until deleted.

    ``erase_on_capture`` models an erase that lands in the window between the coordinator's
    watermark read and its PREPARE: the subject is recorded and its purge runs the moment the node
    is captured. ``purge`` decides whether that erase also finishes.
    """

    def __init__(self, uuids, *, subjects=None, erase_on_capture=(), purge=True):
        self.present = {u: u for u in uuids}
        self.subjects = subjects
        self.secret_uuids = set(erase_on_capture)
        self.erase_on_capture = set(erase_on_capture)
        self.purge = purge
        self.delete_calls: list[list[str]] = []

    def capture_node_state(self, uuid):
        if uuid not in self.present:
            return None
        if uuid in self.erase_on_capture:
            self.erase_on_capture.discard(uuid)
            self.subjects.record_subjects(f"erase-{uuid}", [("NODE_UUID", uuid)])
            if self.purge:
                self.subjects.mark_purged(f"erase-{uuid}")
        properties = {"summary": SECRET} if uuid in self.secret_uuids else {"name": uuid}
        return {"uuid": uuid, "labels": ["Entity"], "properties": properties,
                "relationships": []}

    def fetch_ttl_expired_session_uuids(self, session_id=None):
        return [{"uuid": u} for u in sorted(self.present)]

    def newly_unreferenced_evidence(self, uuids):
        return []

    def delete_entities_returning_uuids(self, uuids, **_kwargs):
        self.delete_calls.append(list(uuids))
        gone = [u for u in uuids if u in self.present]
        for uuid in gone:
            del self.present[uuid]
        return gone


def _rows(journal) -> list[tuple]:
    with sqlite3.connect(journal.db_path) as conn:
        return conn.execute("SELECT * FROM graph_operations").fetchall()


def test_an_erase_between_capture_and_prepare_journals_nothing(journal, subjects) -> None:
    adapter = _Adapter(["n1"], subjects=subjects, erase_on_capture=["n1"])
    coord = DeleteCoordinator(graph_adapter=adapter, journal=journal)

    result = coord.delete_entity("n1")

    assert result["deleted"] == [] and result["skipped"] == ["n1"]
    assert result["reason"] == ERASE_COVERS_TARGETS
    assert SECRET not in repr(_rows(journal))
    assert adapter.present == {"n1": "n1"} and adapter.delete_calls == []


def test_a_batch_deletes_only_the_targets_an_erase_does_not_cover(
    journal, subjects, monkeypatch
) -> None:
    monkeypatch.setenv("MENHIR_AUTO_DELETE_MODE", "on")
    adapter = _Adapter(
        ["n1", "n2", "n3"], subjects=subjects, erase_on_capture=["n2"], purge=False
    )
    coord = DeleteCoordinator(graph_adapter=adapter, journal=journal)

    result = coord.delete_expired_session_nodes()

    assert result["deleted"] == ["n1", "n3"] and result["skipped"] == ["n2"]
    assert sorted(adapter.present) == ["n2"]
    assert SECRET not in repr(_rows(journal))


def test_an_erase_finished_before_the_run_leaves_the_delete_unaffected(journal, subjects) -> None:
    subjects.record_subjects("erase", [("NODE_UUID", "n1")])
    subjects.mark_purged("erase")
    adapter = _Adapter(["n1"], subjects=subjects)
    coord = DeleteCoordinator(graph_adapter=adapter, journal=journal)

    result = coord.delete_entity("n1")

    assert result["deleted"] == ["n1"] and adapter.present == {}
    assert [row["state"] for row in journal.list_by_state("COMMITTED")] == ["COMMITTED"]
