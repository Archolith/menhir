"""Entity-scope planning and restore for the #469 in-place namespace rebuild.

Covers ``plan_entity_scope``/``restore_entity_scope``, the run store's saved scope, and the
CLI planner/restorer; no Neo4j and no network.
"""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.services import graphiti_reextract as rx
from menhir.services.graphiti_replay import PlanEntry, ReplayRefused

# ``menhir.cli`` re-exports the ``ingest_reextract`` command function, so ask for the module.
cli = importlib.import_module("menhir.cli.ingest_reextract")


class RecordingGraph:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        self.calls.append(namespace)
        return {"namespace": namespace, "entities_promoted": 2, "edges_promoted": 3}


class FakeBackend:
    def __init__(self, scopes: dict[str, int]) -> None:
        self._scopes = scopes

    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        return self._scopes


class RefusingBackend:
    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        raise AssertionError("a saved plan must not re-read the live scope")


def _one_row_plan() -> list[dict[str, Any]]:
    row = {"queue_uuid": "q1", "twin_uuid": "t1", "seq": 1,
           "observation_sha256": "sha", "twin_row": {"uuid": "t1"}}
    return [row]


def _make_legacy_store(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE graphiti_rebuild_state (run_id TEXT NOT NULL, namespace TEXT NOT NULL, "
            "plan_sha256 TEXT NOT NULL, planned_at TEXT NOT NULL, erased_at TEXT, "
            "PRIMARY KEY (run_id, namespace))"
        )
        conn.execute(
            "INSERT INTO graphiti_rebuild_state VALUES (?, ?, ?, ?, ?)",
            ("run", "ns1", "abc", "2026-01-01T00:00:00Z", None),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(("counts", "expected"), [
    ({}, rx.SESSION),
    ({"SESSION": 3}, rx.SESSION),
    ({"PERSISTENT": 5}, rx.PERSISTENT),
    ({"PERSISTENT": 5, "SESSION": 0}, rx.PERSISTENT),
])
def test_plan_entity_scope_returns_namespace_scope(
    counts: dict[str, int], expected: str,
) -> None:
    assert rx.plan_entity_scope("ns1", counts) == expected


def test_plan_entity_scope_refuses_unrestorable() -> None:
    with pytest.raises(ReplayRefused, match="mixes entity scopes"):
        rx.plan_entity_scope("ns1", {"PERSISTENT": 2, "SESSION": 1})
    with pytest.raises(ReplayRefused):
        rx.plan_entity_scope("ns1", {"CANDIDATE": 4})


def test_restore_entity_scope_promotes_only_persistent() -> None:
    graph = RecordingGraph()
    result = asyncio.run(rx.restore_entity_scope(graph, "lme-a", rx.PERSISTENT))
    assert result == {"namespace": "lme-a", "entities_promoted": 2, "edges_promoted": 3}
    assert graph.calls == ["lme-a"]
    assert asyncio.run(rx.restore_entity_scope(graph, "lme-a", rx.SESSION)) is None
    assert graph.calls == ["lme-a"]


def test_store_roundtrips_entity_scope(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="PERSISTENT")
        assert store.rebuild_entity_scope("run", "ns1") == "PERSISTENT"
        assert store.rebuild_entity_scope("run", "other") is None
    finally:
        store.close()


def test_store_rejects_bad_entity_scope(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="PERSISTENT")
        with pytest.raises(ValueError, match="entity scope changed"):
            store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="SESSION")
        with pytest.raises(ValueError):
            store.save_rebuild_plan("run", "ns2", _one_row_plan(), entity_scope="")
    finally:
        store.close()


def test_store_adds_entity_scope_to_legacy_db(tmp_path: Path) -> None:
    db = tmp_path / "run.db"
    _make_legacy_store(db)
    store = PaidAnswerStore(db)
    try:
        assert store.rebuild_entity_scope("run", "ns1") is None
    finally:
        store.close()


def test_drop_namespace_removes_entity_scope(tmp_path: Path) -> None:
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="PERSISTENT")
        store.drop_namespace("ns1")
        assert store.rebuild_entity_scope("run", "ns1") is None
    finally:
        store.close()


def test_plan_reads_live_scope_for_unsaved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rx, "plan_namespace", lambda *args, **kwargs: [])
    monkeypatch.setattr(rx, "plan_from_rows", lambda *args, **kwargs: [])
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        sources, unsaved, scopes = cli._plan(
            FakeBackend({"PERSISTENT": 4}), store, ["ns1"], "run", "s1",
        )
        assert sources == []
        assert unsaved == {"ns1"}
        assert scopes == {"ns1": "PERSISTENT"}
    finally:
        store.close()


def test_plan_uses_saved_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rx, "plan_namespace", lambda *args, **kwargs: [])
    monkeypatch.setattr(rx, "plan_from_rows", lambda *args, **kwargs: [])
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="PERSISTENT")
        sources, unsaved, scopes = cli._plan(RefusingBackend(), store, ["ns1"], "run", "s1")
        assert sources == []
        assert unsaved == set()
        assert scopes == {"ns1": "PERSISTENT"}
    finally:
        store.close()


def test_plan_refuses_saved_plan_without_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rx, "plan_namespace", lambda *args, **kwargs: [])
    monkeypatch.setattr(rx, "plan_from_rows", lambda *args, **kwargs: [])
    store = PaidAnswerStore(tmp_path / "run.db")
    try:
        store.save_rebuild_plan("run", "ns1", _one_row_plan(), entity_scope="PERSISTENT")
        store._conn.execute("UPDATE graphiti_rebuild_state SET entity_scope = NULL")
        with pytest.raises(ReplayRefused, match="has no entity scope"):
            cli._plan(RefusingBackend(), store, ["ns1"], "run", "s1")
    finally:
        store.close()


def test_restore_entity_scopes_only_promotes_fully_rebuilt() -> None:
    entries = [
        PlanEntry("a", "qa1", "ta1", 1, None), PlanEntry("a", "qa2", "ta2", 2, None),
        PlanEntry("b", "qb1", "tb1", 1, None), PlanEntry("c", "qc1", "tc1", 1, None),
        PlanEntry("d", "qd1", "td1", 1, None),
    ]
    scope = ["a", "b", "c", "d", "e"]
    entity_scopes = {"a": rx.PERSISTENT, "b": rx.PERSISTENT, "c": rx.PERSISTENT,
                     "d": rx.SESSION, "e": rx.PERSISTENT}
    graph = RecordingGraph()

    def target_has_twin(twin: str) -> bool:
        return twin != "ta2"

    restored = asyncio.run(cli._restore_entity_scopes(
        graph, scope, entries, {"c": "not_ready:qc1"}, entity_scopes, target_has_twin,
    ))
    assert "a" not in restored
    assert "b" in restored
    assert "c" not in restored
    assert "d" not in restored
    assert "e" not in restored
    assert graph.calls == ["b"]
