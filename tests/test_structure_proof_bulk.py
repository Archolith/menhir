"""Contract tests for the bounded Neo4j Lean proof publisher."""

from unittest.mock import patch

import pytest

from menhir.infrastructure import structure_proof_bulk as bulk
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
)

A = bulk.ProofRow("a", "a" * 64, (("b", True), ("c", False)))
B = bulk.ProofRow("b", "b" * 64, ())
C = bulk.ProofRow("c", "c" * 64, ())


def rows():
    yield from (A, B, C)


def test_manifest_includes_empty_sources_and_shared_flags():
    expected = bulk.inspect_manifest(rows)
    assert (expected.sources, expected.links, expected.shared) == (3, 2, 1)
    assert expected == bulk.inspect_manifest(rows, 3)
    assert [len(chunk) for chunk in bulk.batches(rows, 3)] == [1, 2]
    assert expected != bulk.inspect_manifest(lambda: [A, B])
    changed = bulk.ProofRow("a", A.proof_hash, (("b", False), ("c", False)))
    assert expected.digest != bulk.inspect_manifest(lambda: [changed, B, C]).digest


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [A, A],
        [C, B],
        [bulk.ProofRow("a", "bad", ())],
        [bulk.ProofRow("a", A.proof_hash, (("x", True), ("x", False)))],
        [bulk.ProofRow("a", A.proof_hash, (("", True),))],
        [bulk.ProofRow("a", A.proof_hash, (("x", 1),))],
    ],
)
def test_malformed_rows(bad):
    with pytest.raises(ValueError):
        bulk.inspect_manifest(lambda: bad)


def test_never_split_source():
    with pytest.raises(ValueError):
        bulk.inspect_manifest(rows, 2)


class Store:
    def __init__(self):
        self.calls = []

    def execute_write(self, run, timeout_s):
        run(self)

    def execute(self, query, params):
        self.calls.append(query)
        if query in (bulk._WRITE, bulk._REPAIR):
            return [{"sources": len(params["rows"])}]
        if query == bulk._LINKS:
            return [{"links": sum(len(x[2]) for x in params["rows"])}]
        return [{"n": 1}]


def publish(store, source):
    bulk.refresh_bulk(
        store,
        IdentityClaim(project_id="pid", root_key="x", generation=2, host="local"),
        project="gln",
        generation=5,
        revision="one",
        export_revision="two",
        rows=source,
        expected=bulk.inspect_manifest(rows),
        artifact="f" * 64,
        budget=3,
    )


@pytest.fixture
def admission(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bulk.fence, "admit_structure_writer", lambda *a, **kw: calls.append("open")
    )
    monkeypatch.setattr(
        bulk.fence, "release_structure_writer", lambda *a, **kw: calls.append("close")
    )
    return calls


def test_preflight_and_each_transaction_fenced(admission):
    store = Store()
    with pytest.raises(ValueError):
        publish(store, lambda: [A, B])
    assert not store.calls and not admission
    with patch.object(bulk, "lock_structure_project") as lock:
        publish(store, rows)
        assert lock.call_count == 4
        assert all(c.kwargs["scan_generation"] == 5 for c in lock.call_args_list)
    assert admission == ["open", "close"]
    assert store.calls == [
        bulk._OPEN,
        bulk._WRITE,
        bulk._LINKS,
        bulk._WRITE,
        bulk._FINISH,
    ]


def test_changed_stream_never_commits_divergent_chunk(admission):
    store = Store()
    versions = iter(([A, B, C], [A, B]))
    with (
        patch.object(bulk, "lock_structure_project"),
        pytest.raises(StaleStructureScan),
    ):
        publish(store, lambda: next(versions))
    assert admission == ["open", "close"]
    assert store.calls == [bulk._OPEN, bulk._WRITE, bulk._LINKS]


class RepairStore(Store):
    def execute(self, query, params):
        if query == bulk._REPAIR:
            self.batch = params["rows"]
        return super().execute(query, params)


def repair(store, selection, source=rows, budget=3):
    return bulk.repair_sources(
        store,
        IdentityClaim(project_id="pid", root_key="x", generation=2, host="local"),
        project="gln",
        generation=7,
        revision="one",
        export_revision="two",
        rows=source,
        expected=bulk.inspect_manifest(rows),
        artifact="f" * 64,
        paths=frozenset(selection),
        budget=budget,
    )


@pytest.mark.parametrize(
    ("selection", "result"), [(["a"], (1, 2)), (["b", "c"], (2, 0))]
)
def test_repair_only_submits_selected_sources(admission, selection, result):
    store = RepairStore()
    factory = iter([rows()])
    with patch.object(bulk, "lock_structure_project") as lock:
        assert repair(store, selection, lambda: next(factory)) == result
    assert [row[0] for row in store.batch] == selection
    assert lock.call_count == 1 and lock.call_args.kwargs["scan_generation"] == 7
    assert store.calls == ([bulk._REPAIR, bulk._LINKS] if result[1] else [bulk._REPAIR])
    assert admission == ["open", "close"]


@pytest.mark.parametrize("selection", [[], ["missing"], ["a", "b"]])
def test_invalid_repair_never_opens_transaction(admission, selection):
    store = RepairStore()
    with pytest.raises(ValueError):
        repair(store, selection)
    assert not admission and not store.calls


def test_repair_rejects_changes_outside_selected_rows(admission):
    with pytest.raises(ValueError, match="changed evidence"):
        repair(RepairStore(), ["a"], lambda: [A, B])
    assert not admission


def test_incomplete_repair_rolls_back_and_releases_slot(admission):
    store = RepairStore()
    with (
        patch.object(bulk, "lock_structure_project"),
        patch.object(store, "execute", side_effect=[[{"sources": 1}], [{"links": 1}]]),
        pytest.raises(StaleStructureScan),
    ):
        repair(store, ["a"])
    assert admission == ["open", "close"]


def test_unselected_source_can_exceed_repair_budget(admission):
    store = RepairStore()
    with patch.object(bulk, "lock_structure_project"):
        assert repair(store, ["c"], budget=1) == (1, 0)
    assert store.batch == [["c", C.proof_hash, []]]
