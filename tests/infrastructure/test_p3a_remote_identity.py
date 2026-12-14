"""P3a remote-checkout identity -- offline tests with fakes.

Covers the pure logic the online lane cannot be needed for: ``remote_host``
label validation, ``settle_remote_checkout`` against a fake backend (including
its no-filesystem/no-git guarantee), and the structure-name ownership clause
in ``lock_structure_project`` against a recording fake transaction.

The hosted check is patched at
``menhir.infrastructure.hosted_repository_registry.is_hosted`` -- the exact
seam ``settle_remote_checkout`` imports at call time -- so no graph is needed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.repository_identity import remote_key
from menhir.infrastructure import hosted_repository_registry
from menhir.infrastructure.project_identity_binding import (
    BindingState,
    RootBinding,
    binding_host,
    remote_host,
    root_key_for,
)
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    StructureNameOwned,
    lock_structure_project,
)
from menhir.services.project_identity_service import (
    RemoteCheckoutRefused,
    settle_remote_checkout,
)

# Pre-imported so the no-disk test's local imports inside settle_remote_checkout
# are sys.modules hits and cannot touch the filesystem through the import system.
_ = (hosted_repository_registry, remote_key)


# ---------------------------------------------------------------------------
# remote_host label validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    ["a", "laptop-1.lan", "a" * 64, "host123", "a.b-c.d", "0abc", "x" * 63 + "9"],
)
def test_remote_host_accepts_valid_labels(label):
    assert remote_host(label) == f"remote:{label}"


@pytest.mark.parametrize(
    "label",
    [
        "Laptop",  # uppercase
        "LAPTOP-1.LAN",  # uppercase throughout
        "laptop:1",  # colon
        "remote:laptop",  # colon (already-prefixed text is not a label)
        "lap top",  # space inside
        " laptop",  # leading space
        "laptop ",  # trailing space
        "",  # empty
        "a" * 65,  # one character too long
        "laptop_1",  # underscore is not in the label alphabet
        "-laptop",  # must start alphanumeric
        ".laptop",  # must start alphanumeric
    ],
)
def test_remote_host_refuses_invalid_labels(label):
    with pytest.raises(ValueError):
        remote_host(label)


@pytest.mark.parametrize(
    "label",
    ["a", "laptop", "laptop-1.lan", "a" * 64, "host123", "a.b-c.d", "0", "z9"],
)
def test_remote_host_never_equals_binding_host(label):
    """A hostname has no ':', so a remote host can never equal a server host."""
    value = remote_host(label)
    assert value.startswith("remote:")
    assert value != binding_host()


def test_remote_host_never_equals_binding_host_for_every_length():
    host = binding_host()
    for length in range(1, 65):
        value = remote_host("a" * length)
        assert value.startswith("remote:")
        assert value != host


# ---------------------------------------------------------------------------
# settle_remote_checkout against a fake backend
# ---------------------------------------------------------------------------


class _FakeBindings:
    """The ``project_identity_bindings()`` facade: records calls, returns a fixed generation."""

    def __init__(self, backend: _FakeBackend) -> None:
        self._backend = backend

    def bind_project_identity(
        self,
        *,
        project_id: str,
        root_path: str,
        rebind: bool = False,
        resolve_conflict: bool = False,
        publication_pending: bool = False,
        repository: str | None = None,
        host: str | None = None,
    ) -> BindingState:
        self._backend.bind_calls.append(
            {
                "project_id": project_id,
                "root_path": root_path,
                "rebind": rebind,
                "resolve_conflict": resolve_conflict,
                "publication_pending": publication_pending,
                "repository": repository,
                "host": host,
            }
        )
        return BindingState(
            project_id=project_id,
            canonical_root_path=root_path,
            state="bound",
            claim_generation=self._backend.generation,
        )


class _FakeBackend:
    """Minimal backend surface settle_remote_checkout uses: store, lookup, bindings."""

    def __init__(self, bound: RootBinding | None = None, generation: int = 7) -> None:
        self.store = object()
        self.generation = generation
        self._bound = bound
        self.lookup_calls: list[tuple[str, str | None]] = []
        self.bind_calls: list[dict[str, Any]] = []

    def lookup_project_root_binding(
        self, root_path: str, host: str | None = None
    ) -> RootBinding | None:
        self.lookup_calls.append((root_path, host))
        return self._bound

    def project_identity_bindings(self) -> _FakeBindings:
        return _FakeBindings(self)


class _FakeRegistry:
    def __init__(self, hosted: bool) -> None:
        self._hosted = hosted

    def is_hosted(self, key: str) -> bool:
        return self._hosted


def _adapter(monkeypatch, *, bound: RootBinding | None = None, hosted: bool = True):
    backend = _FakeBackend(bound=bound)
    backend.hosted_repositories = lambda: _FakeRegistry(hosted)  # type: ignore[attr-defined]
    return SimpleNamespace(backend=backend), backend


def _init_git_repo_with_different_origin(root: Path) -> bool:
    """Best-effort real git repo at *root* whose origin differs from the pushed one."""
    if shutil.which("git") is None:
        return False
    try:
        subprocess.run(
            ["git", "init", "-q"], cwd=str(root), check=True, capture_output=True, timeout=30
        )
        subprocess.run(
            ["git", "remote", "add", "origin", "https://example.com/different.git"],
            cwd=str(root),
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def test_settle_remote_checkout_never_touches_disk(tmp_path, monkeypatch):
    """No-disk property: root_path is client-sent text, even when it names a real
    directory on this server with a different origin. Any git subprocess, stat,
    exists/samefile check, read_origin or legacy identity read fails the test."""
    root = tmp_path / "checkout"
    root.mkdir()
    _init_git_repo_with_different_origin(root)

    adapter, backend = _adapter(monkeypatch, bound=None, hosted=True)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("settle_remote_checkout touched the filesystem or ran a process")

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", boom)
        m.setattr(os.path, "samefile", boom)
        m.setattr(os.path, "exists", boom)
        m.setattr(os, "stat", boom)
        m.setattr(Path, "exists", boom)
        m.setattr(Path, "stat", boom)
        m.setattr("menhir.infrastructure.git_binding.read_origin", boom)
        m.setattr("menhir.services.project_identity_service.read_origin", boom, raising=False)
        m.setattr("menhir.services.project_identity_service.read_identity", boom, raising=False)

        claim = settle_remote_checkout(
            adapter,
            host_label="laptop",
            root_path=str(root),
            repository="https://example.com/pushed.git",
        )

    assert claim.host == "remote:laptop"
    assert claim.root_key == root_key_for(str(root))
    assert len(backend.bind_calls) == 1
    assert claim.project_id == backend.bind_calls[0]["project_id"]


def test_settle_remote_checkout_new_binding_passes_remote_host_and_mints_uuid4(monkeypatch):
    adapter, backend = _adapter(monkeypatch, bound=None, hosted=True)
    root = "/srv/checkout"
    repository = "https://example.com/repo.git"

    claim = settle_remote_checkout(
        adapter, host_label="laptop", root_path=root, repository=repository
    )

    assert backend.lookup_calls == [(root, "remote:laptop")]
    assert len(backend.bind_calls) == 1
    call = backend.bind_calls[0]
    assert call["host"] == "remote:laptop"
    assert call["rebind"] is False
    assert call["root_path"] == root
    assert call["repository"] == repository
    assert uuid.UUID(call["project_id"]).version == 4
    assert claim.project_id == call["project_id"]
    assert claim.host == "remote:laptop"
    assert claim.generation == backend.generation
    assert claim.root_key == root_key_for(root)


@pytest.mark.parametrize("repository", ["", "   "])
def test_settle_remote_checkout_refuses_empty_repository(monkeypatch, repository):
    adapter, backend = _adapter(monkeypatch, bound=None, hosted=True)

    with pytest.raises(RemoteCheckoutRefused):
        settle_remote_checkout(
            adapter, host_label="laptop", root_path="/srv/checkout", repository=repository
        )

    assert backend.bind_calls == []


def test_settle_remote_checkout_refuses_unhosted_repository(monkeypatch):
    adapter, backend = _adapter(monkeypatch, bound=None, hosted=False)

    with pytest.raises(RemoteCheckoutRefused):
        settle_remote_checkout(
            adapter,
            host_label="laptop",
            root_path="/srv/checkout",
            repository="https://example.com/repo.git",
        )

    assert backend.bind_calls == []


@pytest.mark.parametrize(
    "bound_repository",
    ["https://example.com/other/repo.git", None],
)
def test_settle_remote_checkout_refuses_existing_binding_for_different_repository(
    monkeypatch, bound_repository
):
    """No rebind path: a remote binding for another repository is refused as-is."""
    bound = RootBinding(
        project_id="existing-project", claim_generation=3, repository=bound_repository
    )
    adapter, backend = _adapter(monkeypatch, bound=bound, hosted=True)

    with pytest.raises(RemoteCheckoutRefused):
        settle_remote_checkout(
            adapter,
            host_label="laptop",
            root_path="/srv/checkout",
            repository="https://example.com/pushed/repo.git",
        )

    assert backend.bind_calls == []
    assert backend.lookup_calls == [("/srv/checkout", "remote:laptop")]


def test_settle_remote_checkout_reuses_existing_binding_for_same_repository(monkeypatch):
    """Same remote_key under a different spelling (scp form recorded, https pushed)."""
    bound = RootBinding(
        project_id="existing-project",
        claim_generation=3,
        repository="git@github.com:Example/Repo.git",
    )
    adapter, backend = _adapter(monkeypatch, bound=bound, hosted=True)
    assert remote_key(bound.repository or "") == remote_key("https://github.com/example/repo")

    claim = settle_remote_checkout(
        adapter,
        host_label="laptop",
        root_path="/srv/checkout",
        repository="https://github.com/example/repo",
    )

    assert claim.project_id == bound.project_id
    assert claim.generation == bound.claim_generation
    assert claim.host == "remote:laptop"
    assert claim.root_key == root_key_for("/srv/checkout")
    assert backend.bind_calls == []


# ---------------------------------------------------------------------------
# Structure-name ownership guard in lock_structure_project
# ---------------------------------------------------------------------------


class _FakeTx:
    """Records executed queries; the owners lookup is told apart by its RETURN clause."""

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


def _claim() -> IdentityClaim:
    return IdentityClaim(
        project_id="p3a-project",
        root_key=root_key_for("/srv/menhir"),
        generation=1,
        host="remote:laptop",
    )


def test_lock_structure_project_with_name_appends_ownership_clause():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim, scan_generation=2, structure_name="menhir")

    assert len(tx.calls) == 2
    query, params = tx.calls[1]
    assert params["structure_name"] == "menhir"
    assert "$structure_name" in query
    assert "rival_owners" in query
    assert "structure_role: 'project'" in query


def test_lock_structure_project_with_name_takes_name_lock_before_guard():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim, scan_generation=2, structure_name="menhir")

    lock_query, lock_params = tx.calls[0]
    guard_query, _ = tx.calls[1]
    assert "StructureNameLock" in lock_query and "MERGE" in lock_query
    assert lock_params == {"structure_name": "menhir"}
    assert "StructureNameLock" not in guard_query
    assert "ProjectIdentity" in guard_query


def test_lock_structure_project_without_name_issues_no_name_lock():
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim, scan_generation=2)

    assert len(tx.calls) == 1
    assert not any("StructureNameLock" in q for q, _ in tx.calls)


def test_lock_structure_project_name_owned_raises_structure_name_owned():
    claim = _claim()
    tx = _FakeTx([], owner_rows=[{"id": "owner-project-id"}])

    with pytest.raises(StructureNameOwned) as excinfo:
        lock_structure_project(tx, claim, scan_generation=2, structure_name="menhir")

    assert issubclass(StructureNameOwned, StaleStructureScan)
    message = str(excinfo.value)
    assert "menhir" in message
    assert "owner-project-id" in message
    assert len(tx.calls) == 3  # name lock, guard, owners lookup
    assert tx.calls[2][1]["structure_name"] == "menhir"


def test_lock_structure_project_zero_rows_without_owner_raises_plain_stale():
    claim = _claim()
    tx = _FakeTx([], owner_rows=[])

    with pytest.raises(StaleStructureScan) as excinfo:
        lock_structure_project(tx, claim, scan_generation=2, structure_name="menhir")

    assert type(excinfo.value) is StaleStructureScan


class _RenameTx(_FakeTx):
    """Adds the rename lookup (told apart by its `existing_name` alias)."""

    def __init__(self, rows, existing):
        super().__init__(rows)
        self._existing = existing

    def execute(self, query, params=None):
        if "AS existing_name" in query:
            self.calls.append((query, dict(params or {})))
            return [{"existing_name": n} for n in self._existing]
        return super().execute(query, params)


def test_ownership_clause_gates_a_rename_in_the_same_statement():
    from menhir.infrastructure.structure_write_fence import _STRUCTURE_NAME_OWNERSHIP_CYPHER

    assert "renamed_owners = 0" in _STRUCTURE_NAME_OWNERSHIP_CYPHER
    assert "own.structure_project <> $structure_name" in _STRUCTURE_NAME_OWNERSHIP_CYPHER
    assert "$project_id" in _STRUCTURE_NAME_OWNERSHIP_CYPHER


def test_lock_structure_project_rename_raises_name_conflict():
    """Local ingest and observation apply both reach this: same project_id, new name."""
    from menhir.infrastructure.structure_write_fence import StructureNameConflict

    claim = _claim()
    tx = _RenameTx([], existing=["old-name"])

    with pytest.raises(StructureNameConflict) as excinfo:
        lock_structure_project(tx, claim, scan_generation=2, structure_name="new-name")

    assert issubclass(StructureNameConflict, StaleStructureScan)
    assert not isinstance(excinfo.value, StructureNameOwned)
    message = str(excinfo.value)
    assert "already indexed as 'old-name'" in message
    assert "renaming" in message.lower() and "not supported" in message
    assert "new-name" in message


def test_lock_structure_project_same_name_zero_rows_stays_plain_stale():
    claim = _claim()
    tx = _RenameTx([], existing=[])

    with pytest.raises(StaleStructureScan) as excinfo:
        lock_structure_project(tx, claim, scan_generation=2, structure_name="menhir")

    assert type(excinfo.value) is StaleStructureScan


def test_lock_structure_project_without_name_leaves_query_unchanged():
    """Document writes pass no structure_name: no ownership clause, no extra lookup."""
    claim = _claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim)

    assert len(tx.calls) == 1
    query, params = tx.calls[0]
    assert "structure_name" not in params
    assert "$structure_name" not in query
    assert "rival_owners" not in query

    stale_tx = _FakeTx([])
    with pytest.raises(StaleStructureScan) as excinfo:
        lock_structure_project(stale_tx, claim)
    assert type(excinfo.value) is StaleStructureScan
    assert len(stale_tx.calls) == 1
