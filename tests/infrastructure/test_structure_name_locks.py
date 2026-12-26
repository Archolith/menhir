"""Structure-name locks in lock_structure_project -- offline tests with a fake transaction.

The fake records each statement; the owners lookup is told apart by its ``RETURN DISTINCT
rival.project_id`` clause and the rename lookup by its ``AS existing_name`` alias, in the
style of tests/infrastructure/test_p3a_remote_identity.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.project_identity_binding import root_key_for
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.infrastructure.structure_write_fence import (
    _STRUCTURE_NAME_LOCK_CYPHER,
    _STRUCTURE_NAME_OWNERSHIP_CYPHER,
    _STRUCTURE_NAME_RENAME_CYPHER,
    _STRUCTURE_NAME_RIVAL_CYPHER,
    IdentityClaim,
    StaleStructureScan,
    StructureNameOwned,
    lock_structure_project,
)


class _FakeTx:
    """Records executed queries; owner and rename lookups are told apart by their clauses."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        owner_rows: list[dict[str, Any]] | None = None,
        existing: list[str] | None = None,
    ) -> None:
        self._rows = rows
        self._owner_rows = owner_rows or []
        self._existing = existing or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "RETURN DISTINCT rival.project_id" in query:
            return list(self._owner_rows)
        if "AS existing_name" in query:
            return [{"existing_name": name} for name in self._existing]
        return list(self._rows)


def _claim() -> IdentityClaim:
    return IdentityClaim(
        project_id="name-lock-project",
        root_key=root_key_for("/srv/menhir"),
        generation=1,
        host="remote:laptop",
    )


def test_name_locks_are_sorted_deduplicated_empty_dropped_and_before_guard():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(
        tx,
        claim,
        scan_generation=2,
        structure_name="zeta",
        referred_names=["beta", "alpha", "", "beta", "zeta"],
    )

    assert [q for q, _ in tx.calls[:3]] == [_STRUCTURE_NAME_LOCK_CYPHER] * 3
    assert [p for _, p in tx.calls[:3]] == [
        {"structure_name": name} for name in ("alpha", "beta", "zeta")
    ]
    guard_query, _ = tx.calls[3]
    assert "rival_owners" in guard_query
    assert len(tx.calls) == 4


def test_no_structure_name_and_no_referred_names_takes_no_name_lock():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim, scan_generation=2)

    assert len(tx.calls) == 1
    assert not any("StructureNameLock" in q for q, _ in tx.calls)


def test_referred_names_without_structure_name_are_locked_without_ownership_clause():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(
        tx,
        claim,
        scan_generation=2,
        structure_name=None,
        referred_names=["beta", "alpha"],
    )

    assert [q for q, _ in tx.calls[:2]] == [_STRUCTURE_NAME_LOCK_CYPHER] * 2
    assert [p for _, p in tx.calls[:2]] == [
        {"structure_name": name} for name in ("alpha", "beta")
    ]
    query, params = tx.calls[2]
    assert "rival_owners" not in query
    assert "structure_name" not in params
    assert len(tx.calls) == 3


def test_rename_check_false_locks_name_and_checks_only_rival_owners():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(
        tx,
        claim,
        scan_generation=2,
        structure_name="menhir",
        rename_check=False,
    )

    lock_query, lock_params = tx.calls[0]
    assert "StructureNameLock" in lock_query
    assert lock_params == {"structure_name": "menhir"}
    guard_query, guard_params = tx.calls[1]
    assert guard_params["structure_name"] == "menhir"
    assert "rival_owners" in guard_query
    assert "renamed_owners" not in guard_query
    assert len(tx.calls) == 2


@pytest.mark.parametrize("rename_check", [True, False])
def test_zero_rows_with_owners_raises_structure_name_owned(rename_check):
    claim = _claim()
    tx = _FakeTx([], owner_rows=[{"id": "owner-project-id"}])

    with pytest.raises(StructureNameOwned) as excinfo:
        lock_structure_project(
            tx,
            claim,
            scan_generation=2,
            structure_name="menhir",
            rename_check=rename_check,
        )

    message = str(excinfo.value)
    assert "menhir" in message
    assert "owner-project-id" in message
    assert tx.calls[-1][1]["structure_name"] == "menhir"


def test_zero_rows_without_owner_and_rename_check_false_raises_plain_stale():
    claim = _claim()
    tx = _FakeTx([], owner_rows=[])

    with pytest.raises(StaleStructureScan) as excinfo:
        lock_structure_project(
            tx,
            claim,
            scan_generation=2,
            structure_name="menhir",
            rename_check=False,
        )

    assert type(excinfo.value) is StaleStructureScan
    assert not any("AS existing_name" in q for q, _ in tx.calls)


def test_ownership_cypher_is_rival_plus_rename():
    assert _STRUCTURE_NAME_OWNERSHIP_CYPHER == (
        _STRUCTURE_NAME_RIVAL_CYPHER + _STRUCTURE_NAME_RENAME_CYPHER
    )
    assert "WHERE rival_owners = 0" in _STRUCTURE_NAME_RIVAL_CYPHER
    assert "renamed_owners" not in _STRUCTURE_NAME_RIVAL_CYPHER
    assert "WHERE renamed_owners = 0" in _STRUCTURE_NAME_RENAME_CYPHER


def _recording_tx() -> _FakeTx:
    """A transaction whose guard statement matches one row, so publication succeeds."""
    return _FakeTx([{"project_id": "name-lock-project"}])


def _patched_backend(
    monkeypatch: pytest.MonkeyPatch,
    tx: _FakeTx,
    *,
    write_project: Any = None,
    write_document: Any = None,
) -> Any:
    """The real Neo4j backend over a fake store; admission and the graph writer are stubbed."""
    import menhir.infrastructure.structure_queries as structure_queries
    import menhir.infrastructure.structure_write_fence as fence
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    # A project this small is saved in one step.
    monkeypatch.setattr(
        "menhir.infrastructure.structure_publication.plan_folder_saves", lambda *args: None
    )
    monkeypatch.setattr(
        fence,
        "admit_structure_writer",
        lambda neo4j, *, label="", claim=None: SimpleNamespace(label=label, claim=claim),
    )
    monkeypatch.setattr(fence, "release_structure_writer", lambda neo4j, handle: None)
    writer = SimpleNamespace(write_project=write_project, write_document=write_document)
    monkeypatch.setattr(structure_queries, "StructureGraphWriter", lambda tx, **_: writer)
    return Neo4jBackend(SimpleNamespace(execute_write=lambda work: work(tx)))


def test_publish_locks_own_and_referred_project_names_before_the_guard(monkeypatch):
    tx = _recording_tx()
    backend = _patched_backend(monkeypatch, tx, write_project=lambda *a, **k: {"entities": 0})
    scan = SimpleNamespace(
        project_id="name-lock-project",
        root_path="/srv/menhir",
        identity_generation=1,
        scan_generation=2,
        name="x",
        cross_project_refs=[SimpleNamespace(target_project="y")],
        nested_repos=[SimpleNamespace(name="a-utils")],
    )

    assert backend.write_project_structure(scan, "session-1", "user-1") == {"entities": 0}

    guard_index = next(i for i, (query, _) in enumerate(tx.calls) if "rival_owners" in query)
    locked = [
        params["structure_name"]
        for query, params in tx.calls[:guard_index]
        if query == _STRUCTURE_NAME_LOCK_CYPHER
    ]
    assert locked == ["a-utils", "x", "y"]


def test_write_document_locks_project_name_and_checks_rival_owners_only(monkeypatch):
    tx = _recording_tx()
    written: list[dict[str, Any]] = []
    backend = _patched_backend(
        monkeypatch, tx, write_document=lambda *a, **k: written.append(k)
    )

    backend.write_document(
        "C:/repo/doc.md",
        "content",
        project="proj",
        structure_path="C:/repo/doc.md",
        project_id="name-lock-project",
        identity_generation=1,
        identity_root="C:/repo",
        session_id="s",
        user_id="u",
    )

    lock_query, lock_params = tx.calls[0]
    assert lock_query == _STRUCTURE_NAME_LOCK_CYPHER
    assert lock_params == {"structure_name": "proj"}
    guard_query, guard_params = tx.calls[1]
    assert guard_params["structure_name"] == "proj"
    assert "rival_owners" in guard_query
    assert "renamed_owners" not in guard_query
    assert len(written) == 1


class _FakeNativeStore:
    """A FalkorDB store: the ``cypher_engine`` marker makes ``dialect_for(...).native`` true."""

    cypher_engine = "falkor"

    def __init__(
        self,
        rows: list[dict[str, Any]],
        owner_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = rows
        self._owner_rows = owner_rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "RETURN DISTINCT rival.project_id" in query:
            return list(self._owner_rows)
        return list(self._rows)


def _write_native_document(store: _FakeNativeStore, claim: IdentityClaim) -> None:
    StructureGraphWriter(store).write_document(
        "/srv/menhir/DESIGN.md",
        "content",
        project="menhir",
        structure_path="DESIGN.md",
        structure_project_id=claim.project_id,
        session_id="session",
        user_id="user",
        claim=claim,
    )


def test_native_document_write_checks_rival_owners_in_the_write_command():
    claim = _claim()
    store = _FakeNativeStore([{"uuid": "document-uuid"}])

    _write_native_document(store, claim)

    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert "rival_owners = 0" in query
    assert "renamed_owners" not in query
    assert query.index("rival_owners") < query.index("MERGE (n:Entity")
    assert params["structure_name"] == "menhir"


def test_native_document_write_zero_rows_with_owners_raises_structure_name_owned():
    claim = _claim()
    store = _FakeNativeStore([], owner_rows=[{"id": "owner-project-id"}])

    with pytest.raises(StructureNameOwned) as excinfo:
        _write_native_document(store, claim)

    message = str(excinfo.value)
    assert "menhir" in message
    assert "owner-project-id" in message
    assert "RETURN DISTINCT rival.project_id" in store.calls[1][0]


def test_native_document_write_zero_rows_without_owners_raises_plain_stale():
    claim = _claim()
    store = _FakeNativeStore([], owner_rows=[])

    with pytest.raises(StaleStructureScan) as excinfo:
        _write_native_document(store, claim)

    assert type(excinfo.value) is StaleStructureScan
    assert "RETURN DISTINCT rival.project_id" in store.calls[1][0]
