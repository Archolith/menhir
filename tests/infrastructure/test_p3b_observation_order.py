"""P3b never-backwards observation ordering -- the ``last_observation_at`` CAS.

A client scan carries the time it was observed (``observation_at``, int Unix
ns). Once a newer observation has been applied to a project identity, an
older one must never overwrite it, whatever order the two writes commit in.
The ordering is enforced inside the same guarded statement that locks the
identity (``lock_structure_project`` on Neo4j, the publication guard in
``publish_project`` / native binding refresh on FalkorDB), and the applied
observation is recorded in that statement, so the check and the record
cannot be split by a concurrent commit.

The offline lane pins the query text, the parameter passing and the
diagnosis (``StaleObservation`` naming both times) against a recording fake
executor. The online lane proves the Cypher means what it says on both real
engines: a newer remote scan applies, an older one is refused with the graph
untouched, the unchanged-fingerprint refresh path refuses likewise, two
racing writers end at the newer observation, and ``observation_at=None``
(local ingest) leaves the stored observation untouched.

Run the online lane with ``pytest --run-online``; locally those tests skip
and only the offline lane runs.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.project_identity_binding import (
    PROJECT_IDENTITY_CONSTRAINTS,
    root_key_for,
)
from menhir.infrastructure.project_scanner import DirEntry, FileEntry, ProjectScanResult
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleObservation,
    StaleStructureScan,
    lock_structure_project,
)
from menhir.services.project_identity_service import settle_remote_checkout
from menhir.services.observation_apply import apply_observation
from menhir.snapshot.observation import encode_observation

_NAME = "menhir"
_ROOT = "/srv/menhir"
_REPO_URL = "https://example.com/menhir.git"
_OLDER = 100
_NEWER = 200


# ---------------------------------------------------------------------------
# Offline: lock_structure_project against a recording fake executor
# ---------------------------------------------------------------------------


class _FakeTx:
    """Records executed queries; owners and last-observation lookups are told
    apart by their RETURN clauses, as in test_p3a_remote_identity.py."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        owner_rows: list[dict[str, Any]] | None = None,
        stored_last: int | None = None,
    ) -> None:
        self._rows = rows
        self._owner_rows = owner_rows or []
        self._stored_last = stored_last
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "RETURN DISTINCT rival.project_id" in query:
            return list(self._owner_rows)
        if "p.last_observation_at AS last" in query:
            return [{"last": self._stored_last}]
        return list(self._rows)


def _offline_claim() -> IdentityClaim:
    return IdentityClaim(
        project_id="p3b-project",
        root_key=root_key_for("/srv/menhir"),
        generation=1,
        host="remote:laptop",
    )


def test_lock_structure_project_includes_observation_order_clause_and_param():
    claim = _offline_claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(
        tx, claim, scan_generation=2, structure_name="menhir", observation_at=200
    )

    assert len(tx.calls) == 2  # name lock, then the guard statement
    assert "StructureNameLock" in tx.calls[0][0]
    query, params = tx.calls[1]
    assert params["observation_at"] == 200
    assert params["structure_name"] == "menhir"
    # The never-backwards clause, continuing the publication guard's WHERE.
    assert "$observation_at IS NULL" in query
    assert "p.last_observation_at IS NULL" in query
    assert "$observation_at > p.last_observation_at" in query
    # It sits before the name-ownership clause (which opens a new WITH) and
    # the record clause that stores the applied observation.
    order_at = query.index("$observation_at > p.last_observation_at")
    assert order_at < query.index("rival_owners")
    assert order_at < query.index("SET p.last_observation_at")
    assert "coalesce($observation_at, p.last_observation_at)" in query


def test_lock_structure_project_none_observation_at_passes_none():
    claim = _offline_claim()
    tx = _FakeTx([{"project_id": claim.project_id}])

    lock_structure_project(tx, claim, scan_generation=2, observation_at=None)

    assert len(tx.calls) == 1
    query, params = tx.calls[0]
    assert params["observation_at"] is None
    # The clause is still present; a null observation makes it inert.
    assert "$observation_at > p.last_observation_at" in query


@pytest.mark.parametrize(("stored_last", "observation_at"), [(200, 100), (200, 200)])
def test_lock_structure_project_stale_observation_raises_with_both_times(
    stored_last, observation_at
):
    """Empty rows plus a stored observation >= the presented one is a stale
    observation (equal counts: ordering is strictly after), diagnosed by
    reading the stored value after the guarded statement refused."""
    claim = _offline_claim()
    tx = _FakeTx([], stored_last=stored_last)

    with pytest.raises(StaleObservation) as excinfo:
        lock_structure_project(
            tx, claim, scan_generation=2, observation_at=observation_at
        )

    assert issubclass(StaleObservation, StaleStructureScan)
    message = str(excinfo.value)
    assert str(observation_at) in message
    assert str(stored_last) in message
    assert claim.project_id in message
    assert len(tx.calls) == 2
    assert "p.last_observation_at AS last" in tx.calls[1][0]
    assert tx.calls[1][1]["project_id"] == claim.project_id


def test_lock_structure_project_none_observation_at_never_raises_stale_observation():
    """Local ingest (None) is inert on the failure path too: no diagnosis
    read, and the refusal is the plain stale-scan error, not StaleObservation."""
    claim = _offline_claim()
    tx = _FakeTx([], stored_last=200)

    with pytest.raises(StaleStructureScan) as excinfo:
        lock_structure_project(tx, claim, scan_generation=2, observation_at=None)

    assert type(excinfo.value) is StaleStructureScan
    assert len(tx.calls) == 1


# ---------------------------------------------------------------------------
# Online: both engines, through a hosted remote claim
# ---------------------------------------------------------------------------


@pytest.fixture
def falkor_repo(tmp_path):
    """Embedded FalkorDBLite store, with the shipped phase-one schema."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure import falkor_schema
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "project.rdb")
    falkor_schema.bootstrap_phase_one(repo, require_graphiti=False)
    try:
        yield repo
    finally:
        repo.close()


def _neo4j_adapter(repo) -> MemoryGraphAdapter:
    """Adapter over the guarded test repo, with the real binding constraints."""
    for statement in PROJECT_IDENTITY_CONSTRAINTS:
        repo.execute(statement, {})
    return MemoryGraphAdapter(repo)


def _patch_hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend every repository is hosted, for the cases that are not about the gate."""
    monkeypatch.setattr(
        "menhir.infrastructure.hosted_repository_registry.is_hosted",
        lambda store, key: True,
    )


def _remote_claim(adapter: MemoryGraphAdapter) -> IdentityClaim:
    return settle_remote_checkout(
        adapter, host_label="laptop", root_path=_ROOT, repository=_REPO_URL
    )


def _scan(
    fingerprint: str,
    path: str,
    claim: IdentityClaim,
    generation: int | None,
) -> ProjectScanResult:
    """Gate B's minimal scan shape, under the remote claim's identity."""
    return ProjectScanResult(
        name=_NAME,
        root_path=_ROOT,
        stack="python",
        description="fixture",
        files=[FileEntry(rel_path=path, file_mtime=1.0)],
        files_discovered=1,
        files_eligible=1,
        files_indexed=1,
        scan_fingerprint=fingerprint,
        project_id=claim.project_id,
        identity_generation=claim.generation,
        scan_generation=generation,
    )


def _write(
    adapter: MemoryGraphAdapter,
    scan: ProjectScanResult,
    claim: IdentityClaim,
    observation_at: int | None,
):
    return adapter.backend.write_project_structure(
        scan, "s", "u", host=claim.host, observation_at=observation_at
    )


def _state(repo: Any) -> list[dict[str, Any]]:
    return repo.execute(
        """
        MATCH (n:Entity {structure_project: $name})
        RETURN n.structure_path AS path, n.scan_fingerprint AS fingerprint
        ORDER BY path
        """,
        {"name": _NAME},
    )


def _stored_last_observation_at(repo: Any, project_id: str) -> int | None:
    rows = repo.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) "
        "RETURN p.last_observation_at AS last",
        {"id": project_id},
    )
    if not rows:
        return None
    value = rows[0].get("last")
    return None if value is None else int(value)


def _project_fingerprint(repo: Any, project_id: str) -> str | None:
    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project', "
        "structure_project_id: $id}) RETURN p.scan_fingerprint AS fingerprint",
        {"name": _NAME, "id": project_id},
    )
    return rows[0]["fingerprint"] if rows else None


def _indexed_commit(repo: Any, project_id: str) -> str | None:
    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project', "
        "structure_project_id: $id}) RETURN p.indexed_commit AS commit",
        {"name": _NAME, "id": project_id},
    )
    return rows[0]["commit"] if rows else None


def _older_scan_refused_after_newer(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    assert claim.host == "remote:laptop"

    newer_token = adapter.begin_structure_scan(claim)
    _write(
        adapter,
        _scan("newer-fp", "src/newer.py", claim, newer_token),
        claim,
        observation_at=_NEWER,
    )
    before = _state(repo)
    assert {row["path"] for row in before} == {".", "src/newer.py"}
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER

    # A fresh scan generation, so only the observation gate can refuse it.
    older_token = adapter.begin_structure_scan(claim)
    with pytest.raises(StaleObservation) as excinfo:
        _write(
            adapter,
            _scan("older-fp", "src/older.py", claim, older_token),
            claim,
            observation_at=_OLDER,
        )

    message = str(excinfo.value)
    assert str(_OLDER) in message
    assert str(_NEWER) in message
    assert _state(repo) == before, "the refused older scan changed the graph"
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


def _older_refresh_refused_after_newer(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)

    token = adapter.begin_structure_scan(claim)
    _write(
        adapter,
        _scan("same-fp", "src/a.py", claim, token),
        claim,
        observation_at=_NEWER,
    )
    before = _state(repo)
    before_commit = _indexed_commit(repo, claim.project_id)
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER

    # The unchanged-fingerprint path: same fingerprint, new commit binding.
    # A fresh scan generation, so only the observation gate can refuse it.
    refresh_token = adapter.begin_structure_scan(claim)
    with pytest.raises(StaleObservation) as excinfo:
        adapter.refresh_indexed_binding(
            _NAME,
            "same-fp",
            "new-commit",
            "origin",
            False,
            claim=claim,
            scan_generation=refresh_token,
            observation_at=_OLDER,
        )

    message = str(excinfo.value)
    assert str(_OLDER) in message
    assert str(_NEWER) in message
    assert _state(repo) == before
    assert _indexed_commit(repo, claim.project_id) == before_commit
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


def _concurrent_write(
    adapter: MemoryGraphAdapter,
    scan: ProjectScanResult,
    claim: IdentityClaim,
    observation_at: int,
    barrier: threading.Barrier,
    outcomes: dict[int, Any],
) -> None:
    """One racer in the concurrent case; records its outcome for the main thread.

    A plain ``StaleStructureScan`` (not ``StaleObservation``) is retried: on
    FalkorDB the publication plans its mtime snapshot before the atomic
    guard runs, so the loser of that planning race is refused for the
    snapshot, not the observation. Re-planning against the winner's graph
    then either overwrites it (the newer observation) or reaches the
    observation gate and is refused as stale (the older one). A stale
    observation itself is never retried.
    """
    try:
        barrier.wait(timeout=10)
    except threading.BrokenBarrierError as exc:
        outcomes[observation_at] = exc
        return
    last_exc: StaleStructureScan | None = None
    for _attempt in range(10):
        try:
            adapter.backend.write_project_structure(
                scan, "s", "u", host=claim.host, observation_at=observation_at
            )
        except StaleObservation as exc:
            outcomes[observation_at] = exc
            return
        except StaleStructureScan as exc:
            last_exc = exc
            continue
        except BaseException as exc:  # recorded and asserted in the main thread
            outcomes[observation_at] = exc
            return
        outcomes[observation_at] = "committed"
        return
    outcomes[observation_at] = last_exc


def _concurrent_observation_order_ends_at_newer(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)

    # Both racers present the same current scan generation, issued once
    # before the race, so the generation gate passes for either committer
    # and only observation ordering decides the outcome. (Per-thread tokens
    # would let the later beginner win regardless of observation time --
    # that is Gate B's generation test, not this one.)
    token = adapter.begin_structure_scan(claim)
    scans = {
        _OLDER: _scan("obs-100", "src/obs100.py", claim, token),
        _NEWER: _scan("obs-200", "src/obs200.py", claim, token),
    }
    barrier = threading.Barrier(2)
    outcomes: dict[int, Any] = {}
    threads = [
        threading.Thread(
            target=_concurrent_write,
            args=(adapter, scans[obs], claim, obs, barrier, outcomes),
        )
        for obs in (_OLDER, _NEWER)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    assert outcomes[_NEWER] == "committed"
    older_outcome = outcomes[_OLDER]
    assert older_outcome == "committed" or isinstance(older_outcome, StaleObservation), (
        f"older racer neither committed nor was refused as stale: {older_outcome!r}"
    )
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER
    assert {row["path"] for row in _state(repo)} == {".", "src/obs200.py"}
    assert _project_fingerprint(repo, claim.project_id) == "obs-200"


def _observation(fingerprint: str, path: str) -> dict[str, Any]:
    """A decoded observation for ``apply_observation`` (repository = the hosted one)."""
    scan = _scan(fingerprint, path, _offline_claim(), None)
    # A valid observation lists the parent directory of every nested file.
    scan.directories = [DirEntry(rel_path=path.rpartition("/")[0], purpose="source")]
    scan.indexed_commit = "a" * 40
    scan.indexed_repository = _REPO_URL
    scan.indexed_dirty = False
    return json.loads(encode_observation(scan))


def _apply(adapter, observation: dict[str, Any], observed_at: int, upload_id: str) -> dict:
    return apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path=_ROOT,
        name=_NAME,
        scan_started_at=observed_at,
        principal="u",
        upload_id=upload_id,
    )


class _InterleavingAdapter:
    """Delegates to the real adapter; on the first generation request it first issues the
    newer push's generation, then the older push's, publishes the older push, and hands the
    (now superseded) newer generation back -- B issued 1st, A issued 2nd and published 1st."""

    def __init__(self, inner: MemoryGraphAdapter) -> None:
        self._inner = inner
        self._done = False

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._inner, attr)

    def begin_structure_scan(self, claim: IdentityClaim) -> int:
        if self._done:
            return self._inner.begin_structure_scan(claim)
        self._done = True
        newer_token = self._inner.begin_structure_scan(claim)
        older_token = self._inner.begin_structure_scan(claim)
        older = _scan("obs-100", "src/obs100.py", claim, older_token)
        _write(self._inner, older, claim, observation_at=_OLDER)
        return newer_token


def _superseded_newer_push_is_retried_and_wins(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    proxy = _InterleavingAdapter(adapter)

    result = _apply(proxy, _observation("obs-200", "src/obs200.py"), _NEWER, "up-b")

    assert result["applied"] is True, result
    assert result["attempts"] == 2
    assert {row["path"] for row in _state(repo)} == {".", "src", "src/obs200.py"}
    assert _project_fingerprint(repo, claim.project_id) == "obs-200"
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


def _older_push_after_newer_is_refused_stale_order(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)

    first = _apply(adapter, _observation("obs-200", "src/obs200.py"), _NEWER, "up-b")
    assert first["applied"] is True, first
    before = _state(repo)

    second = _apply(adapter, _observation("obs-100", "src/obs100.py"), _OLDER, "up-a")

    assert second["applied"] is False
    assert second["code"] == "observation.stale_order"
    assert second["attempts"] == 1
    assert _state(repo) == before
    assert _project_fingerprint(repo, claim.project_id) == "obs-200"
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


def _concurrent_apply_ends_at_newer(repo, adapter, monkeypatch):
    """Two real applies race with their own generations; the final graph is the newer push."""
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    barrier = threading.Barrier(2)
    results: dict[int, Any] = {}

    def racer(observed_at: int, fingerprint: str, path: str) -> None:
        try:
            observation = _observation(fingerprint, path)
            barrier.wait(timeout=10)
            results[observed_at] = _apply(adapter, observation, observed_at, f"up-{observed_at}")
        except BaseException as exc:  # asserted in the main thread
            results[observed_at] = exc

    threads = [
        threading.Thread(target=racer, args=(_OLDER, "obs-100", "src/obs100.py")),
        threading.Thread(target=racer, args=(_NEWER, "obs-200", "src/obs200.py")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(thread.is_alive() for thread in threads)
    assert results[_NEWER]["applied"] is True, results[_NEWER]
    older = results[_OLDER]
    assert isinstance(older, dict) and (
        older["applied"] is True or older["code"] == "observation.stale_order"
    ), older
    assert {row["path"] for row in _state(repo)} == {".", "src", "src/obs200.py"}
    assert _project_fingerprint(repo, claim.project_id) == "obs-200"
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


def _none_observation_leaves_last_untouched(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)

    token = adapter.begin_structure_scan(claim)
    _write(
        adapter,
        _scan("newer-fp", "src/newer.py", claim, token),
        claim,
        observation_at=_NEWER,
    )
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER

    # Local ingest carries no observation: it writes, but records nothing.
    local_token = adapter.begin_structure_scan(claim)
    _write(
        adapter,
        _scan("local-fp", "src/local.py", claim, local_token),
        claim,
        observation_at=None,
    )
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER
    assert {row["path"] for row in _state(repo)} == {".", "src/local.py"}
    assert _project_fingerprint(repo, claim.project_id) == "local-fp"

    # The refresh path with None likewise succeeds and leaves it untouched.
    refresh_token = adapter.begin_structure_scan(claim)
    assert adapter.refresh_indexed_binding(
        _NAME,
        "local-fp",
        "local-commit",
        "origin",
        False,
        claim=claim,
        scan_generation=refresh_token,
        observation_at=None,
    )
    assert _indexed_commit(repo, claim.project_id) == "local-commit"
    assert _stored_last_observation_at(repo, claim.project_id) == _NEWER


@pytest.mark.online
def test_older_scan_refused_after_newer_neo4j(test_neo4j_repo, monkeypatch):
    _older_scan_refused_after_newer(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_older_scan_refused_after_newer_falkor(falkor_repo, monkeypatch):
    _older_scan_refused_after_newer(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


@pytest.mark.online
def test_older_refresh_refused_after_newer_neo4j(test_neo4j_repo, monkeypatch):
    _older_refresh_refused_after_newer(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_older_refresh_refused_after_newer_falkor(falkor_repo, monkeypatch):
    _older_refresh_refused_after_newer(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


@pytest.mark.online
def test_concurrent_observation_order_ends_at_newer_neo4j(test_neo4j_repo, monkeypatch):
    _concurrent_observation_order_ends_at_newer(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_concurrent_observation_order_ends_at_newer_falkor(falkor_repo, monkeypatch):
    _concurrent_observation_order_ends_at_newer(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


@pytest.mark.online
def test_superseded_newer_push_is_retried_and_wins_neo4j(test_neo4j_repo, monkeypatch):
    _superseded_newer_push_is_retried_and_wins(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_superseded_newer_push_is_retried_and_wins_falkor(falkor_repo, monkeypatch):
    _superseded_newer_push_is_retried_and_wins(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


@pytest.mark.online
def test_older_push_after_newer_is_refused_stale_order_neo4j(test_neo4j_repo, monkeypatch):
    _older_push_after_newer_is_refused_stale_order(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_older_push_after_newer_is_refused_stale_order_falkor(falkor_repo, monkeypatch):
    _older_push_after_newer_is_refused_stale_order(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


@pytest.mark.online
def test_concurrent_apply_ends_at_newer_neo4j(test_neo4j_repo, monkeypatch):
    _concurrent_apply_ends_at_newer(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_concurrent_apply_ends_at_newer_falkor(falkor_repo, monkeypatch):
    _concurrent_apply_ends_at_newer(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


@pytest.mark.online
def test_none_observation_leaves_last_untouched_neo4j(test_neo4j_repo, monkeypatch):
    _none_observation_leaves_last_untouched(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_none_observation_leaves_last_untouched_falkor(falkor_repo, monkeypatch):
    _none_observation_leaves_last_untouched(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )
