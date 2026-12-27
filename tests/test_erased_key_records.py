"""An erase records retry keys before it deletes (ADR 0028 decision 2), offline.

The real coordinator, journal, checked-write guard, record methods and ``check_rows`` run over an
in-memory graph. That graph only models which nodes a selection returns; the behaviour of the
Cypher selections themselves is proven in ``tests/test_erased_key_records_online.py``.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.erased_keys import (
    CANDIDATE_KEY,
    INGEST_KEY,
    TURN_KEY,
    candidate_stored_key,
    erased_record_key,
)
from menhir.infrastructure import erased_key_records
from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    ErasureUnsealedTargetError,
)
from menhir.infrastructure.erasure_fence import ErasureFenceRepository, SealResult
from menhir.infrastructure.erasure_fence_attempts import (
    ErasureAttemptLostError,
    attempt_entry,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.namespace_erase_members import NamespaceMembers, member_hash
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_request import DAMAGED_REQUEST
from tests.test_erasure_attempt_guard import _GuardStore
from tests.test_erasure_attempt_wiring import KEY, _Fences, _Graph, _Rig

pytestmark = [pytest.mark.unit]

SHAPES = ["memory", "namespace"]


def _silo(node: dict[str, Any]) -> str:
    raw = node["ns"] if node["ns"] is not None else node["gid"]
    return (raw or "").strip() or "default"


def _spelling(node: dict[str, Any]) -> str:
    raw = node["ns"] if node["ns"] is not None else node["gid"]
    return raw or ""


def _identity(node: dict[str, Any]) -> str:
    if node["label"] == "Entity":
        return f"uuid|{node['id']}"
    return f"uuid|{node['id']}" if node["label"] == "Episodic" else f"TurnEvidence|{node['id']}"


def _source(node: dict[str, Any]) -> str | None:
    """The source a candidate's key is built from: ``candidate_source`` wins over ``source``."""
    return node["candidate_source"] if node["candidate_source"] is not None else node["source"]


def _node(
    label: str,
    node_id: str,
    *,
    ns=KEY,
    gid=None,
    key="",
    state="DONE",
    source=None,
    candidate_source=None,
    cluster_id=None,
) -> dict[str, Any]:
    stored = f"key-of-{node_id}" if key == "" else key
    return {
        "label": label, "id": node_id, "ns": ns, "gid": gid, "key": stored, "state": state,
        "source": source, "candidate_source": candidate_source, "cluster_id": cluster_id,
    }


def _candidate(
    node_id: str,
    *,
    ns: str | None = KEY,
    gid: str | None = None,
    source: str | None = "agent",
    candidate_source: str | None = None,
    cluster_id: str | None = "cluster-1",
) -> dict[str, Any]:
    """A candidate ``:Entity`` node: keyed on its namespace, source and cluster id."""
    return _node(
        "Entity", node_id, ns=ns, gid=gid, key=None,
        source=source, candidate_source=candidate_source, cluster_id=cluster_id,
    )


def _candidate_key_of(node: dict[str, Any]) -> str | None:
    """The stored key a candidate node's record is made from, or None when it has no source."""
    source = _source(node)
    if source is None or node["cluster_id"] is None:
        return None
    return candidate_stored_key(_silo(node), source, node["cluster_id"])


class _KeyStore(_GuardStore):
    """The guard's fake store plus keyed nodes and erased-key records."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[dict[str, Any]] = []
        self.records: dict[str, dict[str, str]] = {}
        self.merges = 0
        self.fail_on_merge: set[int] = set()
        self.selections: list[tuple[str, dict[str, Any]]] = []

    def execute_write(self, work: Any, **kwargs: Any) -> Any:
        before = dict(self.records)
        try:
            return super().execute_write(work, **kwargs)
        except Exception:
            self.records = before
            raise

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if "AS silo_key" in query or query.startswith("MATCH (n:Entity)"):
            self.selections.append((query, params))
            return self._select(query, params)
        if "MERGE (k:ErasedRetryKey" in query:
            self.merges += 1
            if self.merges in self.fail_on_merge:
                raise RuntimeError("injected record failure")
            for row in params["rows"]:
                self.records.setdefault(row["record_key"], {**row, "op_id": params["op_id"]})
            return []
        return super()._dispatch(query, params)

    def _select(self, query: str, params: dict[str, Any]) -> list[dict]:
        if query.startswith("MATCH (n:Entity)"):
            return self._select_candidates(params)
        label = "Episodic" if query.startswith("MATCH (n:Episodic)") else "TurnEvidence"
        rows = []
        for node in self.nodes:
            if node["label"] != label or node["key"] is None:
                continue
            if "uuids" in params:
                wanted = node["id"] in params["uuids"]
            else:
                wanted = node["gid"] == params["group_id"] or _silo(node) == params["namespace_key"]
                if "$tenant_namespaces" in query:
                    allowed = params["tenant_namespaces"]
                    wanted = wanted or allowed is None or _spelling(node) in allowed
                wanted = wanted and node["key"] > params["after"]
            if wanted:
                rows.append({
                    "key": node["key"], "identity": _identity(node),
                    "silo_key": _silo(node), "op": None,
                })
        rows.sort(key=lambda row: row["key"])
        return rows[: params["limit"]] if "limit" in params else rows

    def _select_candidates(self, params: dict[str, Any]) -> list[dict]:
        """The candidate ``:Entity`` rows the query asks for, one per record to build."""
        memory = "uuids" in params
        rows = []
        for node in self.nodes:
            if node["label"] != "Entity" or node["cluster_id"] is None:
                continue
            if memory:
                wanted = node["id"] in params["uuids"]
            else:
                wanted = node["gid"] == params["group_id"] and node["id"] > params["after"]
            if wanted:
                rows.append({
                    "cursor": node["id"], "cluster_id": node["cluster_id"],
                    "source": _source(node), "silo_key": _silo(node),
                    "identity": _identity(node), "op": None,
                })
        if memory:
            return rows
        rows.sort(key=lambda row: row["cursor"])
        return rows[: params["limit"]]


class _RealRecords(_Fences):
    """The wiring fake with the real record methods over ``_KeyStore``."""

    record_namespace_keys = ErasureFenceRepository.record_namespace_keys
    record_memory_keys = ErasureFenceRepository.record_memory_keys

    def __init__(self) -> None:
        super().__init__()
        self._store = _KeyStore()
        self.closure: list[str] = []
        self.steal_after_seal = False

    def _seal(self, op_id, attempt_id, owns) -> SealResult:
        result = super()._seal(op_id, attempt_id, owns)
        if self.steal_after_seal:
            self.replace(op_id)
        return SealResult(
            namespace_keys=result.namespace_keys,
            closure_uuids=list(self.closure),
            sealed_epoch=result.sealed_epoch,
        )


class _KeyGraph(_Graph):
    """The wiring graph, whose deletes also remove the nodes they would remove."""

    def __init__(self, fences: _RealRecords) -> None:
        super().__init__(fences)
        self.store: _KeyStore = fences._store

    def _doomed(self, group_id: str, namespace: str | None) -> list[dict[str, Any]]:
        key = (str(namespace or group_id).strip()) or "default"
        return [n for n in self.store.nodes if n["gid"] == group_id or _silo(n) == key]

    def capture_namespace_members(self, group_id, *, namespace=None):
        listed = self._doomed(group_id, namespace)
        return NamespaceMembers(
            frozenset(n["id"] for n in listed),
            frozenset(member_hash(_identity(n)) for n in listed),
            0,
        )

    def capture_namespace_uuids(self, group_id, *, namespace=None):
        return [n["id"] for n in self._doomed(group_id, namespace)]

    def delete_namespace(self, group_id, *, namespace=None, attempt=None):
        done = super().delete_namespace(group_id, namespace=namespace, attempt=attempt)
        gone = self._doomed(group_id, namespace)
        self.store.nodes = [n for n in self.store.nodes if n not in gone]
        return done

    def delete_memory_detailed(self, target, **kwargs):
        done = super().delete_memory_detailed(target, **kwargs)
        for node in list(self.store.nodes):
            if node["id"] != target:
                continue
            if node["label"] == "Episodic" and node["state"] == "PENDING":
                node["key"] = None
            else:
                self.store.nodes.remove(node)
        return done


class _KeyRig(_Rig):
    def __init__(self, tmp_path) -> None:
        self.db = tmp_path / "t.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.fences = _RealRecords()
        self.graph = _KeyGraph(self.fences)
        self.store: _KeyStore = self.fences._store
        self.coord = ErasureCoordinator(
            graph_adapter=self.graph,
            journal=GraphOperationsJournal(db_path=self.db),
            subjects=ErasureSubjectStore(db_path=self.db),
        )
        self.store.nodes = [_node("Episodic", "root"), _node("TurnEvidence", "turn-1")]

    def erase(self, shape: str, **kwargs: Any) -> dict[str, Any]:
        if shape == "memory":
            return self.coord.erase_memory("root", **kwargs)
        return self.coord.erase_namespace(KEY, **kwargs)

    def stored_keys(self) -> set[str]:
        keys = {
            erased_record_key(INGEST_KEY if n["label"] == "Episodic" else TURN_KEY, n["key"])
            for n in self.store.nodes
            if n["key"] is not None and n["label"] != "Entity"
        }
        keys |= {
            erased_record_key(CANDIDATE_KEY, key)
            for n in self.store.nodes
            if n["label"] == "Entity" and (key := _candidate_key_of(n)) is not None
        }
        return keys

    def alive(self) -> set[str]:
        return {n["id"] for n in self.store.nodes}


def _fail() -> None:
    raise RuntimeError("injected")


def _closed_and_prepared(rig: _KeyRig) -> None:
    assert rig.fences.released == []
    assert rig.fences.entry()[0] == [rig.row()["op_id"]]
    assert rig.row()["state"] == "PREPARED"


# ---------------------------------------------------------------- the key


def test_record_key_separates_types_and_refuses_bad_input() -> None:
    assert erased_record_key(TURN_KEY, "k") != erased_record_key(INGEST_KEY, "k")
    assert re.fullmatch("[0-9a-f]{64}", erased_record_key(TURN_KEY, "k"))
    for key_type, stored in [("other", "k"), (TURN_KEY, ""), (INGEST_KEY, "")]:
        with pytest.raises(ValueError):
            erased_record_key(key_type, stored)


# ---------------------------------------------------------------- what is recorded


@pytest.mark.parametrize(
    "scope", [KEY, "default"], ids=["named-silo", "default-silo"]
)
def test_namespace_records_are_exactly_the_keys_that_disappear(tmp_path, scope) -> None:
    rig = _KeyRig(tmp_path)
    spellings = [KEY, f"  {KEY} "] if scope == KEY else [None, "", "default", "   "]
    rig.store.nodes = [
        _node(label, f"{label}-{i}", ns=ns)
        for label in ("Episodic", "TurnEvidence")
        for i, ns in enumerate(spellings)
    ] + [
        _node("Episodic", "group-only", ns="elsewhere", gid=scope),
        _node("Episodic", "pending", ns=scope, state="PENDING"),
        _node("Episodic", "no-key", ns=scope, key=None),
        _node("TurnEvidence", "no-turn-key", ns=scope, key=None),
        _node("Episodic", "other", ns="another"),
        _node("TurnEvidence", "other-turn", ns="another"),
    ]
    before = rig.stored_keys()

    assert rig.coord.erase_namespace(scope)["reason"] == "erased"

    assert rig.alive() == {"other", "other-turn"}
    assert set(rig.store.records) == before - rig.stored_keys()
    assert {r["namespace_key"] for r in rig.store.records.values()} == {scope}


def test_memory_records_are_exactly_the_keys_that_disappear(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.closure = ["pending", "turn-1", "no-key"]
    rig.store.nodes += [
        _node("Episodic", "pending", state="PENDING"),
        _node("Episodic", "no-key", key=None),
        _node("Episodic", "bystander"),
    ]
    before = rig.stored_keys()

    assert rig.erase("memory")["reason"] == "erased"

    assert "pending" in rig.alive()  # kept as a tombstone without its key
    assert set(rig.store.records) == before - rig.stored_keys()
    assert len(rig.store.records) == 3


def test_the_turn_selection_also_carries_the_turn_purge_scope(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.erase("namespace")
    scoped = {
        query.split(")")[0]: "$tenant_namespaces" in query
        for query, _ in rig.store.selections
    }
    assert scoped == {
        "MATCH (n:Entity": False,
        "MATCH (n:Episodic": False,
        "MATCH (n:TurnEvidence": True,
    }


def test_a_blank_logical_namespace_leaves_out_the_turn_purge_scope() -> None:
    """The purge is skipped then, and its unbound parameter would match every turn."""
    store = _KeyStore()
    store.fence("default").erasing_ops = ["op"]
    store.fence("default").erasing_attempts = [attempt_entry("op", "a")]
    store.nodes = [_node("TurnEvidence", "other-turn", ns="another")]

    ErasureFenceRepository(store).record_namespace_keys(
        ErasureAttempt("op", "a"), "group", "   "
    )

    assert len(store.selections) == 3 and store.records == {}
    assert all("$tenant_namespaces" not in query for query, _ in store.selections)


@pytest.mark.parametrize("namespace", [None, "", "  "], ids=["null", "empty", "blank"])
def test_the_key_from_writer_inputs_equals_the_recorded_key(namespace) -> None:
    """The writer merges on the blank namespaces as the default silo, so the record is that key."""
    store = _KeyStore()
    store.fence("default").erasing_ops = ["op"]
    store.fence("default").erasing_attempts = [attempt_entry("op", "a")]
    store.nodes = [_candidate("c-1", ns=namespace, gid="default")]

    ErasureFenceRepository(store).record_memory_keys(ErasureAttempt("op", "a"), ["c-1"], None)

    assert set(store.records) == {
        erased_record_key(CANDIDATE_KEY, candidate_stored_key(namespace, "agent", "cluster-1"))
    }


def test_candidate_source_wins_over_source(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [_candidate("c-1", ns=KEY, gid=KEY, candidate_source="human")]

    rig.erase("namespace")

    assert set(rig.store.records) == {
        erased_record_key(CANDIDATE_KEY, candidate_stored_key(KEY, "human", "cluster-1"))
    }


def test_a_null_source_is_not_recorded_and_does_not_end_the_paging(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [
        _candidate("c-1", ns=KEY, gid=KEY, source=None),
        _candidate("c-2", ns=KEY, gid=KEY, source=None),
        _candidate("c-3", ns=KEY, gid=KEY),
    ]
    expected = rig.stored_keys()

    rig.erase("namespace")

    assert set(rig.store.records) == expected and len(expected) == 1


def test_more_than_one_page_of_candidates_is_fully_recorded(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [
        _candidate(f"c-{i}", ns=KEY, gid=KEY, cluster_id=f"cluster-{i}") for i in range(5)
    ]
    expected = rig.stored_keys()

    rig.erase("namespace")

    assert set(rig.store.records) == expected and len(expected) == 5


def test_separator_characters_in_a_candidate_key_cannot_collide(tmp_path) -> None:
    """A quote, comma, bracket or NUL in one part cannot forge the key of another split."""
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [
        _candidate("a", ns=KEY, gid=KEY, source='a","b', cluster_id="c"),
        _candidate("b", ns=KEY, gid=KEY, source="a", cluster_id='b","c'),
        _candidate("c", ns=KEY, gid=KEY, source="a\x00", cluster_id="b"),
        _candidate("d", ns=KEY, gid=KEY, source="a", cluster_id="\x00b"),
        _candidate("e", ns=KEY, gid=KEY, source="a][", cluster_id="b"),
        _candidate("f", ns=KEY, gid=KEY, source="a", cluster_id="][b"),
    ]
    expected = rig.stored_keys()

    rig.erase("namespace")

    assert len(expected) == 6 and set(rig.store.records) == expected


def test_another_namespace_gives_another_key() -> None:
    store = _KeyStore()
    store.fence(KEY).erasing_ops = ["op"]
    store.fence(KEY).erasing_attempts = [attempt_entry("op", "a")]
    store.nodes = [
        _candidate("mine", ns=KEY, gid=KEY),
        _candidate("other", ns="another", gid="another"),
    ]

    ErasureFenceRepository(store).record_memory_keys(
        ErasureAttempt("op", "a"), ["mine", "other"], None
    )

    assert set(store.records) == {
        erased_record_key(CANDIDATE_KEY, candidate_stored_key(KEY, "agent", "cluster-1")),
        erased_record_key(CANDIDATE_KEY, candidate_stored_key("another", "agent", "cluster-1")),
    }


def test_a_memory_erase_records_a_candidate_target(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.closure = ["c-1"]
    rig.store.nodes = [_candidate("c-1", ns=KEY, gid=KEY)]
    before = rig.stored_keys()

    assert rig.erase("memory")["reason"] == "erased"

    assert before - rig.stored_keys() == set(rig.store.records)
    assert set(rig.store.records) == {
        erased_record_key(CANDIDATE_KEY, candidate_stored_key(KEY, "agent", "cluster-1"))
    }


def test_a_memory_erase_refuses_a_foreign_namespace_candidate(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.closure = ["foreign-c"]
    rig.store.nodes = [_candidate("foreign-c", ns="another", gid="another")]

    with pytest.raises(PermissionError):
        rig.erase("memory", caller_namespace=KEY)

    assert rig.store.records == {} and "foreign-c" in rig.alive() and rig.graph.events == []


def test_a_reset_with_a_candidate_node_records_nothing(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [_candidate("c-1", ns=KEY, gid=KEY)]

    assert rig.erase("namespace", reset=True)["reason"] == "erased"

    assert rig.store.records == {} and rig.alive() == set()


def test_a_legacy_raw_turn_key_leaves_no_text_in_a_record(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    text = "remember my passport number"
    rig.store.nodes = [_node("TurnEvidence", "legacy", key=text)]
    rig.erase("namespace")
    [record] = rig.store.records.values()
    assert all(text not in str(value) for value in record.values())
    assert set(record) == {"record_key", "key_type", "namespace_key", "op_id"}


def test_the_merge_keeps_the_first_op_and_stamps_no_scope_property() -> None:
    assert erased_key_records._MERGE.endswith(
        "ON CREATE SET k.key_type = row.key_type, k.namespace_key = row.namespace_key, "
        "k.op_id = $op_id"
    )
    assert "ON MATCH" not in erased_key_records._MERGE


# ---------------------------------------------------------------- order and failure


@pytest.mark.parametrize("shape", SHAPES)
def test_a_failed_record_deletes_nothing_and_a_retry_finishes(tmp_path, shape) -> None:
    rig = _KeyRig(tmp_path)
    rig.store.fail_on_merge = {1}
    before = rig.alive()
    with pytest.raises(RuntimeError, match="injected record failure"):
        rig.erase(shape)

    assert rig.alive() == before and rig.graph.events == [] and rig.store.records == {}
    _closed_and_prepared(rig)

    expected = rig.stored_keys() if shape == "namespace" else {erased_record_key(INGEST_KEY, "key-of-root")}
    assert rig.replay() == "REPLAYED"
    assert set(rig.store.records) == expected


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("point", ["after-seal", "between-batches", "before-delete"])
def test_a_crash_around_the_recording_ends_with_every_key_once(
    tmp_path, monkeypatch, shape, point
) -> None:
    if shape == "memory" and point == "between-batches":
        pytest.skip("a memory erase records in one write")
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    rig = _KeyRig(tmp_path)
    rig.store.nodes += [_node("Episodic", f"e-{i}") for i in range(4)]
    rig.fences.closure = [f"e-{i}" for i in range(4)]
    expected = rig.stored_keys()
    if shape == "memory":
        expected -= {erased_record_key(TURN_KEY, "key-of-turn-1")}
    if point == "after-seal":
        rig.fences.seal_error = "after"
    elif point == "between-batches":
        rig.store.fail_on_merge = {2}
    else:
        rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase(shape)
    assert rig.graph.events == []
    _closed_and_prepared(rig)

    rig.fences.seal_error = None
    rig.graph.hooks.clear()
    assert rig.replay() == "REPLAYED"
    assert set(rig.store.records) == expected


@pytest.mark.parametrize("keys", [2, 4, 5], ids=["one-batch", "exact-batches", "remainder"])
def test_every_key_is_recorded_across_batch_boundaries(tmp_path, monkeypatch, keys) -> None:
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    rig = _KeyRig(tmp_path)
    rig.store.nodes = [_node("Episodic", f"e-{i}") for i in range(keys)]
    expected = rig.stored_keys()
    rig.erase("namespace")
    assert set(rig.store.records) == expected and len(expected) == keys


def test_a_replay_records_nothing_for_an_unlisted_keyed_node(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("namespace")
    rig.graph.hooks.clear()
    rig.store.nodes.append(_node("Episodic", "late"))

    assert rig.replay() == "DRIFTED"

    assert erased_record_key(INGEST_KEY, "key-of-late") not in rig.store.records
    assert "late" in rig.alive()
    assert rig.row()["state"] == "NEEDS_REVIEW"


def test_a_scoped_memory_erase_records_nothing_for_a_foreign_node(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.closure = ["foreign"]
    rig.store.nodes.append(_node("Episodic", "foreign", ns="another"))

    with pytest.raises(PermissionError) as caught:
        rig.erase("memory", caller_namespace=KEY)

    assert "another" not in str(caught.value) and "key-of" not in str(caught.value)
    assert rig.store.records == {} and "foreign" in rig.alive() and rig.graph.events == []


def test_an_unsealed_attempt_records_nothing_for_a_present_node() -> None:
    store = _KeyStore()
    store.nodes = [_node("Episodic", "root")]
    with pytest.raises(ErasureUnsealedTargetError):
        ErasureFenceRepository(store).record_memory_keys(
            ErasureAttempt("op", "a", sealed=False), ["root"], None
        )
    assert store.records == {}


class _UnorderedKeyStore(_KeyStore):
    """Returns the newest node first unless the selection asks for key order."""

    def _select(self, query: str, params: dict[str, Any]) -> list[dict]:
        rows = super()._select(query, {**params, "limit": len(self.nodes)})
        if "ORDER BY key" not in query:
            rows.reverse()
        return rows[: params["limit"]]


def test_batches_page_in_key_order(monkeypatch) -> None:
    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 2)
    store = _UnorderedKeyStore()
    store.nodes = [_node("Episodic", f"e-{i}") for i in range(5)]
    store.fence(KEY).erasing_ops = ["op"]
    store.fence(KEY).erasing_attempts = [attempt_entry("op", "a")]

    ErasureFenceRepository(store).record_namespace_keys(ErasureAttempt("op", "a"), KEY, KEY)

    assert len(store.records) == 5


def test_an_unsealed_namespace_attempt_records_nothing() -> None:
    store = _KeyStore()
    store.nodes = [_node("Episodic", "root")]
    with pytest.raises(ErasureUnsealedTargetError):
        ErasureFenceRepository(store).record_namespace_keys(
            ErasureAttempt("op", "a", sealed=False), KEY, KEY
        )
    assert store.records == {}


def test_recording_also_locks_the_namespace_fence() -> None:
    """The op is listed on another fence only, so the namespace lock comes from the caller."""
    store = _KeyStore()
    store.nodes = [_node("Episodic", "root")]
    store.fence("elsewhere").erasing_ops = ["op"]
    store.fence("elsewhere").erasing_attempts = [attempt_entry("op", "a")]
    store.fence(KEY)  # exists and lists no op

    ErasureFenceRepository(store).record_namespace_keys(ErasureAttempt("op", "a"), KEY, KEY)

    assert len(store.records) == 1
    assert store.fence(KEY).lock_nonce is not None


def test_a_memory_replay_keeps_the_record_of_an_already_deleted_target(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.closure = ["second"]
    rig.store.nodes.append(_node("Episodic", "second"))

    def fail_on_second() -> None:
        if rig.graph.events:
            _fail()

    rig.graph.hooks["before_delete"] = fail_on_second
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    assert "root" not in rig.alive() and "second" in rig.alive()
    first_run = dict(rig.store.records)

    rig.graph.hooks.clear()
    assert rig.replay() == "REPLAYED"
    assert rig.store.records == first_run
    assert set(first_run) == {
        erased_record_key(INGEST_KEY, "key-of-root"),
        erased_record_key(INGEST_KEY, "key-of-second"),
    }


@pytest.mark.parametrize("shape", SHAPES)
def test_an_attempt_that_was_replaced_records_nothing(tmp_path, shape) -> None:
    rig = _KeyRig(tmp_path)
    rig.fences.steal_after_seal = True
    with pytest.raises(ErasureAttemptLostError):
        rig.erase(shape)
    assert rig.store.records == {} and rig.graph.events == []


# ---------------------------------------------------------------- reset


def test_a_reset_and_its_replay_record_nothing_and_keep_earlier_records(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.store.records = {"earlier": {"record_key": "earlier"}}
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("namespace", reset=True)
    assert set(rig.store.records) == {"earlier"}

    rig.graph.hooks.clear()
    assert rig.replay() == "REPLAYED"
    assert set(rig.store.records) == {"earlier"} and rig.alive() == set()

    rig.store.nodes = [_node("Episodic", "again")]
    assert rig.erase("namespace")["reason"] == "erased"
    assert set(rig.store.records) == {"earlier", erased_record_key(INGEST_KEY, "key-of-again")}


def test_an_unreadable_stored_mode_quarantines_the_replay_as_damaged(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("namespace", reset=True)
    op_id = rig.row()["op_id"]
    request = json.loads(rig.row()["request_json"]) | {"mode": "unknown"}
    rig.sql(
        "UPDATE graph_operations SET request_json = ? WHERE op_id = ?", json.dumps(request), op_id
    )
    alive = rig.alive()
    events = list(rig.graph.events)

    rig.graph.hooks.clear()
    assert rig.replay() == "DRIFTED"
    assert rig.store.records == {}
    assert rig.alive() == alive
    assert rig.graph.events == events
    row = rig.row()
    assert row["state"] == "NEEDS_REVIEW"
    assert row["last_error"] == DAMAGED_REQUEST


def test_a_named_finish_of_a_damaged_reset_records_keys(tmp_path) -> None:
    rig = _KeyRig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.erase("namespace", reset=True)
    expected = rig.stored_keys()
    op_id = rig.row()["op_id"]
    request = json.loads(rig.row()["request_json"]) | {"mode": "unknown"}
    rig.sql(
        "UPDATE graph_operations SET request_json = ? WHERE op_id = ?", json.dumps(request), op_id
    )

    rig.graph.hooks.clear()
    assert rig.replay() == "DRIFTED"
    assert rig.row()["state"] == "NEEDS_REVIEW"

    result = ops.complete_erasure(
        rig.coord.journal,
        {"EXPLICIT_ERASURE": rig.coord},
        op_id,
        by="alice",
        apply=True,
        include_newer=True,
        namespace=KEY,
    )

    assert result["ok"], result
    assert set(rig.store.records) == expected

@pytest.mark.parametrize("shape", SHAPES)
def test_a_real_fence_without_an_attempt_refuses_to_delete(tmp_path, shape) -> None:
    rig = _KeyRig(tmp_path)
    with pytest.raises(RuntimeError, match="without a fence attempt"):
        if shape == "namespace":
            rig.coord._delete_namespace_graph(KEY, namespace=None, mode="erase")
        else:
            rig.coord._delete_memory_targets("op", ["root"], {})
    assert rig.graph.events == []


# ---------------------------------------------------------------- exclusions and schema


def test_no_namespace_erase_predicate_selects_the_record_label() -> None:
    from menhir.infrastructure.memory_queries_core import NAMESPACE_ERASE_PREDICATE
    from menhir.infrastructure.memory_queries_namespace_erase import (
        NAMESPACE_ERASE_PREDICATE_NATIVE,
    )

    for predicate in (NAMESPACE_ERASE_PREDICATE, NAMESPACE_ERASE_PREDICATE_NATIVE):
        assert "ErasedRetryKey" not in predicate
        # every alternative after the group_id one is restricted to a label
        assert predicate.strip().startswith("n.group_id = $group_id")
        assert re.findall(r"\bOR \(n\b(?!:[A-Za-z])", predicate) == []


@pytest.mark.parametrize(
    "backend",
    ["neo4j-export", "neo4j-replay", "falkor-export", "falkor-replay"],
)
def test_exports_leave_the_record_label_out(backend) -> None:
    from menhir.infrastructure.falkor_backend.exports_reads import ExportsReadsMixin
    from menhir.infrastructure.falkor_backend.timeline_replay import (
        TimelineReplayMixin as FalkorReplay,
    )
    from menhir.infrastructure.neo4j_backend.timeline_replay import TimelineReplayMixin

    method = {
        "neo4j-export": TimelineReplayMixin.subject_export_nodes,
        "neo4j-replay": TimelineReplayMixin.replay_semantic_nodes,
        "falkor-export": ExportsReadsMixin.subject_export_nodes,
        "falkor-replay": FalkorReplay.replay_semantic_nodes,
    }[backend]
    queries: list[str] = []
    store = SimpleNamespace(execute=lambda query, *_a, **_k: queries.append(query) or [])
    for namespace in (None, "default", "team"):
        method(SimpleNamespace(_store=store), namespace)
    assert len(queries) == 3
    assert all("AND NOT n:ErasedRetryKey" in query for query in queries)


def test_neo4j_schema_indexes_the_record() -> None:
    from menhir.infrastructure.schema import _node_index_queries

    ddl = "\n".join(_node_index_queries())
    assert "FOR (n:ErasedRetryKey) ON (n.record_key)" in ddl
    assert "FOR (n:ErasedRetryKey) ON (n.op_id)" in ddl


@pytest.mark.parametrize("name", ["erased_retry_key_record_key_idx", "erased_retry_key_op_id_idx"])
def test_an_existing_install_without_the_index_is_not_ready(name: str) -> None:
    """Startup runs the DDL only when the schema is not ready, so a missing index must say so."""
    from menhir.infrastructure import falkor_schema
    from menhir.infrastructure.neo4j_backend.schema_structure import SchemaStructureMixin
    from menhir.infrastructure.schema import (
        PHASE_ONE_REQUIRED_CONSTRAINTS,
        PHASE_ONE_REQUIRED_INDEXES,
        get_phase1_bootstrap_queries,
    )

    def neo4j_ready(online: list[str]) -> bool:
        constraints = [
            {"name": n, "type": t, "entityType": e, "labelsOrTypes": list(labels), "properties": list(props)}
            for n, t, e, labels, props in PHASE_ONE_REQUIRED_CONSTRAINTS
        ]
        store = SimpleNamespace(
            execute=lambda query, **_k: [{"names": online}] if "SHOW INDEXES" in query else constraints
        )
        return SchemaStructureMixin.phase_one_schema_ready(
            SimpleNamespace(_store=store), schema_only=True
        )

    others = [index for index in PHASE_ONE_REQUIRED_INDEXES if index != name]
    assert neo4j_ready(list(PHASE_ONE_REQUIRED_INDEXES))
    assert not neo4j_ready(others)
    assert any(f"CREATE INDEX {name} " in query for query in get_phase1_bootstrap_queries())

    def falkor_ready(names: list[str]) -> bool:
        rows = [
            {
                "label": label, "entitytype": "NODE", "status": "OPERATIONAL",
                "types": {prop: [kind] for prop in props},
            }
            for label, props, kind in (falkor_schema.INDEXES[n] for n in names)
        ]
        return falkor_schema._indexes_ready(rows, falkor_schema._requirements(True))

    assert falkor_ready(list(falkor_schema.INDEXES))
    assert not falkor_ready([index for index in falkor_schema.INDEXES if index != name])
