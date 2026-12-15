"""P3a remote-checkout identity against a REAL Neo4j (and FalkorDBLite).

The offline lane proves the calling code; only a real graph proves the Cypher
means what it says -- that a ``remote:`` host binding is a different identity
from a server-local binding for the same root text, that admission refuses a
claim presented under the wrong host, and that the structure-name ownership
clause in the publication guard refuses a second bound identity writing a
name another bound identity owns.

Neo4j cases use the guarded ``test_neo4j_repo`` fixture from tests/conftest.py
(the disposable :7688 instance; it wipes the database after each test).
Structure-publication cases also run on FalkorDBLite, following
test_gateb_structure_publication_online.py, whose ``graph`` fixture
parametrises neo4j/falkor for exactly these writes. Writes go through
``adapter.backend.write_project_structure(..., host=claim.host)``: the
backend is where P3a put the ``host=`` kwarg, and a remote claim must present
its ``remote:`` host there or admission would judge it as a server-local
claim. ``begin_structure_scan`` / ``refresh_indexed_binding`` go through the
adapter as in Gate B, because the claim itself carries the host.

Run with ``pytest --run-online``; there is no server on a plain dev host, so
locally these are collection-only.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from menhir.domain.repository_identity import remote_key
from menhir.infrastructure.hosted_repository_registry import (
    ensure_hosted_repository_schema,
    host_repository,
    is_hosted,
    unhost_repository,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.project_identity_binding import (
    PROJECT_IDENTITY_CONSTRAINTS,
    binding_host,
    root_key_for,
)
from menhir.infrastructure.project_scanner import FileEntry, ProjectScanResult
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleIdentityClaim,
    StaleStructureScan,
    StructureNameOwned,
    admit_structure_writer,
    release_structure_writer,
)
from menhir.services.project_identity_service import (
    RemoteCheckoutRefused,
    settle_remote_checkout,
)

pytestmark = [pytest.mark.online]

#: The structure name every collision case fights over, and the server-local
#: root text the local project is bound at. Root text is never read from disk
#: here: bindings are made directly, and the remote root is client-sent text.
_NAME = "menhir"
_LOCAL_ROOT = "/srv/menhir"
_REPO_URL = "https://example.com/menhir.git"


@pytest.fixture
def falkor_repo(tmp_path):
    """Embedded FalkorDBLite store, following Gate B's falkor branch."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "project.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _neo4j_adapter(repo) -> MemoryGraphAdapter:
    """Adapter over the guarded test repo, with the real binding constraints created.

    The DDL is the shipped one (as in test_cf257_identity_binding_online.py),
    not a copy: a test that creates its own constraint proves nothing about
    the one the schema bootstrap ships.
    """
    for statement in PROJECT_IDENTITY_CONSTRAINTS:
        repo.execute(statement, {})
    return MemoryGraphAdapter(repo)


def _patch_hosted(monkeypatch) -> None:
    """Pretend every repository is hosted, for the cases that are not about the gate."""
    monkeypatch.setattr(
        "menhir.infrastructure.hosted_repository_registry.is_hosted",
        lambda store, key: True,
    )


def _local_claim(
    adapter: MemoryGraphAdapter,
    root: str,
    *,
    project_id: str | None = None,
    rebind: bool = False,
    repository: str | None = None,
) -> IdentityClaim:
    """Bind a server-local identity at *root* (default host) and claim it."""
    project_id = project_id or str(uuid.uuid4())
    binding = adapter.backend.project_identity_bindings().bind_project_identity(
        project_id=project_id, root_path=root, rebind=rebind, repository=repository
    )
    return IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(root),
        generation=binding.claim_generation,
        host=binding_host(),
    )


def _remote_claim(adapter: MemoryGraphAdapter, root: str) -> IdentityClaim:
    return settle_remote_checkout(
        adapter, host_label="laptop", root_path=root, repository=_REPO_URL
    )


def _scan(
    name: str,
    root: str,
    claim: IdentityClaim,
    fingerprint: str,
    path: str,
    generation: int | None,
) -> ProjectScanResult:
    """Gate B's minimal scan shape."""
    return ProjectScanResult(
        name=name,
        root_path=root,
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


def _write(adapter: MemoryGraphAdapter, scan: ProjectScanResult, claim: IdentityClaim):
    return adapter.backend.write_project_structure(scan, "s", "u", host=claim.host)


def _state(repo: Any, name: str) -> list[dict[str, Any]]:
    return repo.execute(
        """
        MATCH (n:Entity {structure_project: $name})
        RETURN n.structure_path AS path, n.scan_fingerprint AS fingerprint
        ORDER BY path
        """,
        {"name": name},
    )


def _entity_count(repo: Any, name: str) -> int:
    rows = repo.execute(
        "MATCH (n:Entity {structure_project: $name}) RETURN count(n) AS n",
        {"name": name},
    )
    return int(rows[0]["n"])


def _project_fingerprint(repo: Any, name: str, project_id: str) -> str | None:
    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project', "
        "structure_project_id: $id}) RETURN p.scan_fingerprint AS fingerprint",
        {"name": name, "id": project_id},
    )
    return rows[0]["fingerprint"] if rows else None


def _binding_row(repo: Any, project_id: str) -> dict[str, Any]:
    return repo.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) RETURN coalesce(p.state, 'bound') AS state, "
        "coalesce(p.claim_generation, 0) AS gen, p.bound_host AS host",
        {"id": project_id},
    )[0]


def _binding_count(repo: Any, root: str, host: str) -> int:
    rows = repo.execute(
        "MATCH (p:ProjectIdentity) WHERE p.bound_host = $host AND p.root_key = $rk "
        "AND coalesce(p.state, 'bound') = 'bound' RETURN count(p) AS n",
        {"host": host, "rk": root_key_for(root)},
    )
    return int(rows[0]["n"])


def _identity_count(repo: Any) -> int:
    rows = repo.execute("MATCH (p:ProjectIdentity) RETURN count(p) AS n", {})
    return int(rows[0]["n"])


def _alias_count(repo: Any, key: str) -> int:
    rows = repo.execute(
        "MATCH (a:RepositoryAlias {kind: 'remote', key: $key}) RETURN count(a) AS n",
        {"key": key},
    )
    return int(rows[0]["n"])


# ---------------------------------------------------------------------------
# (a) A remote checkout of the same root text is a separate identity
# ---------------------------------------------------------------------------


def test_remote_checkout_is_a_separate_identity_from_server_local(test_neo4j_repo, monkeypatch):
    repo = test_neo4j_repo
    adapter = _neo4j_adapter(repo)
    _patch_hosted(monkeypatch)
    root = f"/srv/p3a-{uuid.uuid4().hex[:8]}"

    local_claim = _local_claim(adapter, root, repository="https://example.com/local.git")
    before = _binding_row(repo, local_claim.project_id)

    remote_claim = _remote_claim(adapter, root)

    assert remote_claim.project_id != local_claim.project_id
    assert remote_claim.host == "remote:laptop"
    assert remote_claim.root_key == local_claim.root_key, "same root text, different host"
    assert _binding_row(repo, remote_claim.project_id)["host"] == "remote:laptop"

    # The server-local binding and its generation are untouched by the remote settle.
    after = _binding_row(repo, local_claim.project_id)
    assert after == before
    assert after["host"] == binding_host()

    # The remote claim is admitted under its own host...
    handle = admit_structure_writer(repo, label="p3a-remote", claim=remote_claim)
    release_structure_writer(repo, handle)

    # ...but neither claim can be presented under the other host.
    remote_as_local = IdentityClaim(
        project_id=remote_claim.project_id,
        root_key=remote_claim.root_key,
        generation=remote_claim.generation,
        host=binding_host(),
    )
    with pytest.raises(StaleIdentityClaim):
        admit_structure_writer(repo, label="p3a-forged", claim=remote_as_local)

    local_as_remote = IdentityClaim(
        project_id=local_claim.project_id,
        root_key=local_claim.root_key,
        generation=local_claim.generation,
        host=remote_claim.host,
    )
    with pytest.raises(StaleIdentityClaim):
        admit_structure_writer(repo, label="p3a-forged", claim=local_as_remote)


# ---------------------------------------------------------------------------
# (b) Structure-name ownership: one bound identity per name
# ---------------------------------------------------------------------------


def _name_collision_local_first(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    local_claim = _local_claim(adapter, _LOCAL_ROOT)
    token = adapter.begin_structure_scan(local_claim)
    _write(
        adapter,
        _scan(_NAME, _LOCAL_ROOT, local_claim, "local-fp", "src/local.py", token),
        local_claim,
    )
    before = _state(repo, _NAME)
    before_count = _entity_count(repo, _NAME)
    assert before_count > 0

    remote_claim = _remote_claim(adapter, _LOCAL_ROOT)
    assert remote_claim.project_id != local_claim.project_id
    remote_token = adapter.begin_structure_scan(remote_claim)
    with pytest.raises(StructureNameOwned):
        _write(
            adapter,
            _scan(_NAME, _LOCAL_ROOT, remote_claim, "remote-fp", "src/remote.py", remote_token),
            remote_claim,
        )

    assert _state(repo, _NAME) == before, "the refused remote write changed local nodes"
    assert _entity_count(repo, _NAME) == before_count


def _name_collision_remote_first(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    local_claim = _local_claim(adapter, _LOCAL_ROOT)

    remote_claim = _remote_claim(adapter, _LOCAL_ROOT)
    remote_token = adapter.begin_structure_scan(remote_claim)
    _write(
        adapter,
        _scan(_NAME, _LOCAL_ROOT, remote_claim, "remote-fp", "src/remote.py", remote_token),
        remote_claim,
    )
    before = _state(repo, _NAME)
    before_count = _entity_count(repo, _NAME)
    assert before_count > 0

    local_token = adapter.begin_structure_scan(local_claim)
    with pytest.raises(StructureNameOwned):
        _write(
            adapter,
            _scan(_NAME, _LOCAL_ROOT, local_claim, "local-fp", "src/local.py", local_token),
            local_claim,
        )

    assert _state(repo, _NAME) == before, "the refused local write changed remote nodes"
    assert _entity_count(repo, _NAME) == before_count


def _name_collision_superseded_owner_may_be_replaced(repo, adapter, monkeypatch):
    """identity_action=new equivalent: transferring the local root to a fresh
    identity supersedes the old owner, and the new identity may write the name."""
    _patch_hosted(monkeypatch)
    old_claim = _local_claim(adapter, _LOCAL_ROOT)
    token = adapter.begin_structure_scan(old_claim)
    _write(
        adapter,
        _scan(_NAME, _LOCAL_ROOT, old_claim, "old-fp", "src/old.py", token),
        old_claim,
    )

    # While the old owner is bound, a remote identity is refused the name.
    remote_claim = _remote_claim(adapter, _LOCAL_ROOT)
    remote_token = adapter.begin_structure_scan(remote_claim)
    with pytest.raises(StructureNameOwned):
        _write(
            adapter,
            _scan(_NAME, _LOCAL_ROOT, remote_claim, "remote-fp", "src/remote.py", remote_token),
            remote_claim,
        )

    # Transfer the local root to a new identity (rebind=True, as `new` does).
    new_claim = _local_claim(adapter, _LOCAL_ROOT, rebind=True)
    assert new_claim.project_id != old_claim.project_id
    assert _binding_row(repo, old_claim.project_id)["state"] == "superseded"

    new_token = adapter.begin_structure_scan(new_claim)
    _write(
        adapter,
        _scan(_NAME, _LOCAL_ROOT, new_claim, "new-fp", "src/new.py", new_token),
        new_claim,
    )
    assert _project_fingerprint(repo, _NAME, new_claim.project_id) == "new-fp"


def test_name_collision_local_owner_refuses_remote_write_neo4j(test_neo4j_repo, monkeypatch):
    _name_collision_local_first(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch)


def test_name_collision_local_owner_refuses_remote_write_falkor(falkor_repo, monkeypatch):
    _name_collision_local_first(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


def test_name_collision_remote_owner_refuses_local_write_neo4j(test_neo4j_repo, monkeypatch):
    _name_collision_remote_first(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch)


def test_name_collision_remote_owner_refuses_local_write_falkor(falkor_repo, monkeypatch):
    _name_collision_remote_first(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


def test_name_collision_superseded_owner_may_be_replaced_neo4j(test_neo4j_repo, monkeypatch):
    _name_collision_superseded_owner_may_be_replaced(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


def test_name_collision_superseded_owner_may_be_replaced_falkor(falkor_repo, monkeypatch):
    _name_collision_superseded_owner_may_be_replaced(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


# ---------------------------------------------------------------------------
# (c) Binding refresh under a name owned by another bound identity
# ---------------------------------------------------------------------------


def _refresh_refused_for_name_owned_by_another_identity(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    local_claim = _local_claim(adapter, _LOCAL_ROOT)
    token = adapter.begin_structure_scan(local_claim)
    _write(
        adapter,
        _scan(_NAME, _LOCAL_ROOT, local_claim, "local-fp", "src/local.py", token),
        local_claim,
    )

    remote_claim = _remote_claim(adapter, _LOCAL_ROOT)
    remote_token = adapter.begin_structure_scan(remote_claim)
    with pytest.raises(StructureNameOwned):
        adapter.refresh_indexed_binding(
            _NAME,
            "local-fp",
            "new-commit",
            "origin",
            False,
            claim=remote_claim,
            scan_generation=remote_token,
        )

    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project', "
        "structure_project_id: $id}) RETURN p.indexed_commit AS commit",
        {"name": _NAME, "id": local_claim.project_id},
    )
    assert rows[0]["commit"] != "new-commit"


def test_refresh_refused_for_name_owned_by_another_identity_neo4j(test_neo4j_repo, monkeypatch):
    _refresh_refused_for_name_owned_by_another_identity(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


def test_refresh_refused_for_name_owned_by_another_identity_falkor(falkor_repo, monkeypatch):
    _refresh_refused_for_name_owned_by_another_identity(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


# ---------------------------------------------------------------------------
# (d) The hosted gate, with the real registry
# ---------------------------------------------------------------------------


def test_hosted_gate_with_real_registry(test_neo4j_repo):
    repo = test_neo4j_repo
    adapter = _neo4j_adapter(repo)
    ensure_hosted_repository_schema(repo)

    token = uuid.uuid4().hex[:8]
    remote_url = f"https://example.com/p3a-{token}/repo.git"
    key = remote_key(remote_url)
    hosted_root = f"/srv/p3a-hosted-{token}"
    unhosted_root = f"/srv/p3a-unhosted-{token}"

    # Unhosted: settle refuses and creates neither an identity nor an alias.
    with pytest.raises(RemoteCheckoutRefused):
        settle_remote_checkout(
            adapter, host_label="laptop", root_path=hosted_root, repository=remote_url
        )
    assert _identity_count(repo) == 0
    assert _alias_count(repo, key) == 0

    # Hosted: settle binds the remote checkout.
    host_repository(repo, remote_url, hosted_by="p3a-test")
    assert is_hosted(repo, key) is True
    claim = settle_remote_checkout(
        adapter, host_label="laptop", root_path=hosted_root, repository=remote_url
    )
    assert claim.host == "remote:laptop"
    assert _binding_count(repo, hosted_root, "remote:laptop") == 1

    # Unhosted again: a NEW root settles nothing and creates nothing; the
    # existing binding is left exactly as it was.
    unhost_repository(repo, remote_url)
    assert is_hosted(repo, key) is False
    with pytest.raises(RemoteCheckoutRefused):
        settle_remote_checkout(
            adapter, host_label="laptop", root_path=unhosted_root, repository=remote_url
        )
    assert _binding_count(repo, unhosted_root, "remote:laptop") == 0
    assert _binding_count(repo, hosted_root, "remote:laptop") == 1
    assert _identity_count(repo) == 1
    assert _alias_count(repo, key) == 1


# ---------------------------------------------------------------------------
# Name ownership under concurrency (Neo4j: StructureNameLock serialises writers)
# ---------------------------------------------------------------------------

_RACE_ROUNDS = 20


def test_concurrent_publish_of_one_unclaimed_name_has_one_owner_neo4j(
    test_neo4j_repo, monkeypatch
):
    """Two DIFFERENT bound identities publish the same unclaimed name at once, many rounds.

    Each writer write-locks only its own :ProjectIdentity, and the project entity is MERGEd on
    (structure_project_id, structure_path), so nothing but the per-name lock stops both from
    reading "no owner" and committing two project entities under one name.
    """
    import threading

    from menhir.infrastructure.schema import HOSTED_REPOSITORY_CONSTRAINTS

    repo = test_neo4j_repo
    adapter = _neo4j_adapter(repo)
    for statement in HOSTED_REPOSITORY_CONSTRAINTS:
        repo.execute(statement, {})
    _patch_hosted(monkeypatch)

    for round_no in range(_RACE_ROUNDS):
        name = f"race-{uuid.uuid4().hex[:10]}"
        roots = [f"/srv/race-{round_no}-{side}-{uuid.uuid4().hex[:6]}" for side in ("a", "b")]
        claims = [_local_claim(adapter, root) for root in roots]
        scans = []
        for side, root, claim in zip(("a", "b"), roots, claims, strict=True):
            token = adapter.begin_structure_scan(claim)
            scans.append(_scan(name, root, claim, f"fp-{side}", f"src/{side}.py", token))
        barrier = threading.Barrier(2)
        outcomes: list[Any] = [None, None]

        def _run(i: int) -> None:
            barrier.wait(timeout=30)
            try:
                outcomes[i] = _write(adapter, scans[i], claims[i])
            except Exception as exc:  # noqa: BLE001 - the outcome is asserted below
                outcomes[i] = exc

        threads = [threading.Thread(target=_run, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        refused = [o for o in outcomes if isinstance(o, StaleStructureScan)]
        committed = [o for o in outcomes if isinstance(o, dict)]
        projects = repo.execute(
            "MATCH (n:Entity {structure_project: $name, structure_role: 'project'}) "
            "RETURN n.structure_project_id AS id",
            {"name": name},
        )
        assert len(committed) == 1 and len(refused) == 1, (
            f"round {round_no}: outcomes={outcomes!r} projects={len(projects)}"
        )
        assert isinstance(refused[0], StructureNameOwned), f"round {round_no}: {refused[0]!r}"
        assert len(projects) == 1, f"round {round_no}: {len(projects)} project entities"


# ---------------------------------------------------------------------------
# (c) Local ingest of an indexed folder under a new name is refused up front
# ---------------------------------------------------------------------------


def _local_rename_refused_before_scan(repo, adapter, tmp_path, monkeypatch):
    """Ingest a folder as A, re-ingest it as B: refused, B absent, A untouched."""
    import asyncio
    from types import SimpleNamespace

    import menhir.core.backend_runtime_data_ops_ingest as ingest_mod
    from menhir.core import ingest_guard
    from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
    from menhir.infrastructure.structure_write_fence import StructureNameConflict

    _patch_hosted(monkeypatch)
    monkeypatch.setattr(ingest_guard, "allowed_ingest_roots", lambda: [tmp_path])
    monkeypatch.setattr(ingest_mod, "get_request_tier", lambda: "operator")
    root = tmp_path / "renamed-checkout"
    root.mkdir()
    (root / "main.py").write_text("print('hi')\n", encoding="utf-8")

    ops = RuntimeProviderDataOpsMixin()

    async def _off_loop(fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    ops._off_loop = _off_loop  # type: ignore[method-assign]
    ops.built = SimpleNamespace(graph_adapter=adapter)

    async def ingest(name: str, **kw: Any):
        result = await ops.scan_and_write_project(
            str(root), name=name, force=True, session_id="s", user_id="u", **kw
        )
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return result

    first = asyncio.run(ingest("rename-a", identity_action="new"))
    assert first["project_id"]
    before = _state(repo, "rename-a")
    assert before, "the first ingest did not write"
    assert _project_fingerprint(repo, "rename-a", first["project_id"])

    with pytest.raises(StructureNameConflict) as excinfo:
        asyncio.run(ingest("rename-b"))

    assert "already indexed as 'rename-a'" in str(excinfo.value)
    assert _entity_count(repo, "rename-b") == 0, "the refused rename wrote a B project"
    assert _state(repo, "rename-a") == before, "the refused rename changed A"

    # Same folder, same name stays a normal re-ingest.
    again = asyncio.run(ingest("rename-a"))
    assert again["project_id"] == first["project_id"]


def test_local_rename_refused_before_scan_neo4j(test_neo4j_repo, tmp_path, monkeypatch):
    _local_rename_refused_before_scan(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path, monkeypatch
    )


def test_local_rename_refused_before_scan_falkor(falkor_repo, tmp_path, monkeypatch):
    _local_rename_refused_before_scan(
        falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path, monkeypatch
    )
