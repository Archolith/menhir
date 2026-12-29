"""P3b observation parity against a REAL Neo4j (and FalkorDBLite).

A local ingest and a remote observation upload describe the same checkout, but under
distinct project names in the same graph. The online lane proves the graph the server
stores for a client observation is structurally the same graph a local ingest stores,
and that the query surface returns the same answers once the project name text is
normalised away.

Neo4j cases use the guarded ``test_neo4j_repo`` fixture from tests/conftest.py
(the disposable :7688 instance; it wipes the database after each test). Falkor cases
use ``FalkorLiteRepository`` plus ``falkor_schema.bootstrap_phase_one(repo, require_graphiti=False)``,
following tests/infrastructure/test_p3b_observation_order.py.

Local ingest runs the real adapter write path: ``settle_project_identity`` for the
server-local binding, ``begin_structure_scan`` for the graph-issued token, then
``MemoryGraphAdapter.write_project_structure`` with a ``ProjectScanner`` walk of the
real tmp_path directory (the same shape test_consumer_session_e2e uses online).

Remote apply hosts the repository with the real registry, scans the same directory
with ``scan_observation``, round-trips ``encode_observation``/``decode_observation``,
then calls ``apply_observation`` with root_path='/client/par' and a distinct name.

Graph comparison: nodes and edges are read through Cypher via ``repo.execute`` for
each project name. Volatile/write metadata is stripped before comparing --
``structure_project`` (the distinct names), ``structure_project_id``, ``root_path``,
host, ``file_mtime``/``created_at``/``last_accessed``/``last_observation_at``,
``scan_fingerprint``, coverage counts, ``session_id``/``user_id`` and generation
properties. What remains is the structural shape: paths, roles, names, symbol/edge
facts and relationship types.

Run with ``pytest --run-online``; locally these are collection-only.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import falkor_schema
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.hosted_repository_registry import (
    ensure_hosted_repository_schema,
    host_repository,
    unhost_repository,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.structure_write_fence import IdentityClaim
from menhir.infrastructure.project_identity_binding import (
    PROJECT_IDENTITY_CONSTRAINTS,
    binding_host,
    root_key_for,
)
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.services.observation_apply import apply_observation
from menhir.services.project_identity_service import (
    settle_project_identity,
    settle_remote_checkout,
)
from menhir.snapshot.observation import decode_observation, encode_observation
from menhir.snapshot.observation_scan import scan_observation

pytestmark = [pytest.mark.online]

REMOTE_URL = "https://example.com/p3b-parity/par.git"
LOCAL_NAME = "par-local"
REMOTE_NAME = "par-remote"
STALE_NAME = "par-stale"
COLLISION_ROOT = "/same/root"
LOCAL_COLLISION_NAME = "shared-local"
REMOTE_COLLISION_NAME = "shared-remote"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def falkor_repo(tmp_path):
    """Embedded FalkorDBLite store, with the shipped phase-one schema."""
    pytest.importorskip("redislite.falkordb_client")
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_parity_repo(root: Path) -> Path:
    """A small git-free Python project: functions calling each other, plus a test."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "alpha.py").write_text(
        'def compute(x: int) -> int:\n    """Compute one step."""\n    return x + 1\n',
        encoding="utf-8",
    )
    (root / "beta.py").write_text(
        "from alpha import compute\n\n"
        "def use_it(value: int) -> int:\n    \"\"\"Use compute.\"\"\"\n    return compute(value)\n",
        encoding="utf-8",
    )
    (root / "test_beta.py").write_text(
        "from beta import use_it\n\n"
        "def test_use_it() -> None:\n    assert use_it(2) == 3\n",
        encoding="utf-8",
    )
    return root


def _ingest_local(adapter: MemoryGraphAdapter, root: Path, name: str) -> str:
    """Ingest the real local path under a server-local identity; return the project id."""
    claim, resolution = settle_project_identity(
        adapter, root_path=str(root), display_name=name, identity_action="new"
    )
    assert claim is not None, resolution.as_dict()
    scan_generation = adapter.begin_structure_scan(claim)
    scan = ProjectScanner().scan(str(root), name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.scan_generation = scan_generation
    adapter.write_project_structure(scan, "ingest-session", "ingest-user", host=claim.host)
    return claim.project_id


def _host_remote_repository(repo: Any) -> None:
    """Register the fixture remote so remote checkouts can bind (as in p3a online tests)."""
    ensure_hosted_repository_schema(repo)
    host_repository(repo, REMOTE_URL, hosted_by="p3b-test")


def _remote_apply(
    adapter: MemoryGraphAdapter,
    repo: Any,
    root: Path,
    name: str,
    scan_started_at: int,
    *,
    principal: str = "tester",
    upload_id: str = "u1",
    client_root: str = "/client/par",
) -> dict[str, Any]:
    """Scan the same dir as an observation, encode/decode it, and apply it remotely."""
    _host_remote_repository(repo)
    scan = scan_observation(root)
    scan.indexed_repository = REMOTE_URL
    observation = decode_observation(encode_observation(scan))
    return apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path=client_root,
        name=name,
        scan_started_at=scan_started_at,
        principal=principal,
        upload_id=upload_id,
    )


_NODE_QUERY = """
MATCH (n:Entity {structure_project: $name})
RETURN n.structure_path AS structure_path,
       n.structure_role AS structure_role,
       n.name AS name,
       n.content AS content,
       n.stack AS stack,
       n.indexed_description AS indexed_description,
       n.symbol_kind AS symbol_kind,
       n.symbol_line AS symbol_line,
       n.symbol_signature AS symbol_signature,
       n.symbol_parent AS symbol_parent,
       n.symbol_decorator AS symbol_decorator,
       n.structure_stack_root AS structure_stack_root,
       n.structure_test_runner AS structure_test_runner,
       n.hot_count AS hot_count,
       n.symbols_truncated AS symbols_truncated,
       n.source AS source,
       n.source_confidence AS source_confidence,
       n.group_id AS group_id,
       n.summary AS summary,
       n.type AS type,
       n.scope AS scope,
       n.user_flagged AS user_flagged,
       n.root_path AS root_path,
       n.structure_project_id AS structure_project_id,
       n.scan_fingerprint AS scan_fingerprint,
       n.last_observation_at AS last_observation_at,
       n.file_mtime AS file_mtime,
       n.created_at AS created_at,
       n.last_accessed AS last_accessed,
       n.session_id AS session_id,
       n.user_id AS user_id
"""

_EDGE_QUERY = """
MATCH (a:Entity {structure_project: $name})-[r]->(b:Entity {structure_project: $name})
RETURN type(r) AS rel,
       a.structure_path AS src,
       b.structure_path AS dst,
       r.source AS source,
       r.mechanism AS mechanism,
       r.evidence AS evidence,
       r.rel_path AS rel_path,
       r.created_at AS created_at
ORDER BY rel, src, dst
"""

_VOLATILE_NODE_KEYS = {
    "root_path",
    "structure_project_id",
    "scan_fingerprint",
    "last_observation_at",
    "file_mtime",
    "created_at",
    "last_accessed",
    "session_id",
    "user_id",
}
_VOLATILE_EDGE_KEYS = {"created_at"}


def _structure_snapshot(repo: Any, name: str) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Read the normalised node and edge sets for one structure project name.

    The comparison deliberately excludes the display name and identity/host/write
    metadata, so two differently named projects describing the same checkout compare
    equal.
    """
    node_rows = repo.execute(_NODE_QUERY, {"name": name})
    edge_rows = repo.execute(_EDGE_QUERY, {"name": name})

    nodes: list[tuple[Any, ...]] = []
    for row in node_rows:
        normalized = {
            key: value
            for key, value in row.items()
            if key not in _VOLATILE_NODE_KEYS and value is not None
        }
        # The project node's display name IS the project name under comparison.
        if normalized.get("structure_role") == "project" and normalized.get("name") == name:
            normalized["name"] = "<project>"
        nodes.append(tuple(sorted(normalized.items())))

    edges: list[tuple[Any, ...]] = []
    for row in edge_rows:
        normalized = {
            key: ("" if value is None else value)
            for key, value in row.items()
            if key not in _VOLATILE_EDGE_KEYS
        }
        edges.append(tuple(sorted(normalized.items())))

    return (tuple(sorted(nodes)), tuple(sorted(edges)))


def _project_root(repo: Any, name: str) -> str | None:
    rows = repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project'}) "
        "RETURN p.root_path AS root_path LIMIT 1",
        {"name": name},
    )
    return str(rows[0]["root_path"]) if rows and rows[0].get("root_path") is not None else None


def _entity_count(repo: Any, name: str) -> int:
    rows = repo.execute(
        "MATCH (n:Entity {structure_project: $name}) RETURN count(n) AS n",
        {"name": name},
    )
    return int(rows[0]["n"])


def _query_outputs(adapter: MemoryGraphAdapter, name: str) -> dict[str, Any]:
    """The same query surface the query_structure MCP tool uses, per project name."""
    return {
        "overview": adapter.query_structure(name, "overview"),
        "dependencies": adapter.query_structure(name, "dependencies"),
        "calls": adapter.query_structure(name, "cross_refs"),
        "symbols": adapter.query_structure(name, "symbols", path=""),
        "blast_radius": adapter.query_structure(
            name, "blast_radius", file_paths=["alpha.py"]
        ),
        "affected_tests": adapter.query_structure(
            name, "affected_tests", file_paths=["alpha.py"]
        ),
    }


def _normalise_project_text(payload: Any, local_name: str, remote_name: str) -> str:
    text = json.dumps(payload, sort_keys=True, default=str)
    # Distinct names; normalise both to one placeholder so only project-name text differs.
    text = text.replace(remote_name, "<project>").replace(local_name, "<project>")
    return text


def _bind_and_ingest_at_root(
    adapter: MemoryGraphAdapter, root: Path, root_path: str, name: str
) -> str:
    """Bind a server-local identity at *root_path* and ingest *root* under it."""
    binding = adapter.backend.project_identity_bindings().bind_project_identity(
        project_id=str(uuid.uuid4()),
        root_path=root_path,
        rebind=False,
        repository=None,
    )
    claim = IdentityClaim(
        project_id=binding.project_id,
        root_key=root_key_for(root_path),
        generation=binding.claim_generation,
        host=binding_host(),
    )
    scan_generation = adapter.begin_structure_scan(claim)
    scan = ProjectScanner().scan(str(root), name)
    scan.root_path = root_path
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.scan_generation = scan_generation
    adapter.write_project_structure(scan, "ingest-session", "ingest-user", host=claim.host)
    return claim.project_id


# ---------------------------------------------------------------------------
# (1) Graph parity: local ingest vs remote observation, distinct names, same graph
# ---------------------------------------------------------------------------


def _graph_parity(repo: Any, adapter: MemoryGraphAdapter, tmp_path: Path) -> None:
    root = _make_parity_repo(tmp_path / "parity")
    local_id = _ingest_local(adapter, root, LOCAL_NAME)
    result = _remote_apply(adapter, repo, root, REMOTE_NAME, time.time_ns())

    assert result["applied"] is True
    assert result["outcome"] == "written"
    assert result["project_id"] != local_id, "remote apply is a separate identity"
    assert _structure_snapshot(repo, LOCAL_NAME) == _structure_snapshot(
        repo, REMOTE_NAME
    ), "local ingest and remote observation describe the same structure"


def test_graph_parity_local_and_remote_observation_neo4j(test_neo4j_repo, tmp_path):
    _graph_parity(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path)


def test_graph_parity_local_and_remote_observation_falkor(falkor_repo, tmp_path):
    _graph_parity(falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path)


# ---------------------------------------------------------------------------
# (2) query_structure parity: same answers for the two names
# ---------------------------------------------------------------------------


def _query_structure_parity(repo: Any, adapter: MemoryGraphAdapter, tmp_path: Path) -> None:
    root = _make_parity_repo(tmp_path / "parity-query")
    _ingest_local(adapter, root, LOCAL_NAME)
    result = _remote_apply(adapter, repo, root, REMOTE_NAME, time.time_ns())
    assert result["applied"] is True

    local_outputs = _query_outputs(adapter, LOCAL_NAME)
    remote_outputs = _query_outputs(adapter, REMOTE_NAME)

    # The project name text itself differs; everything structural must match.
    assert _normalise_project_text(local_outputs, LOCAL_NAME, REMOTE_NAME) == (
        _normalise_project_text(remote_outputs, LOCAL_NAME, REMOTE_NAME)
    )
    assert local_outputs["overview"]["project"] == LOCAL_NAME
    assert remote_outputs["overview"]["project"] == REMOTE_NAME


def test_query_structure_parity_neo4j(test_neo4j_repo, tmp_path):
    _query_structure_parity(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path)


def test_query_structure_parity_falkor(falkor_repo, tmp_path):
    _query_structure_parity(falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path)


# ---------------------------------------------------------------------------
# (3) Collision: same root text, separate project ids, local graph untouched
# ---------------------------------------------------------------------------


def _collision_same_root(repo: Any, adapter: MemoryGraphAdapter, tmp_path: Path) -> None:
    root = tmp_path / "shared"
    root.mkdir()
    (root / "only.py").write_text("def only() -> None:\n    pass\n", encoding="utf-8")

    local_id = _bind_and_ingest_at_root(adapter, root, COLLISION_ROOT, LOCAL_COLLISION_NAME)
    before_root = _project_root(repo, LOCAL_COLLISION_NAME)
    before_snapshot = _structure_snapshot(repo, LOCAL_COLLISION_NAME)
    assert before_root == COLLISION_ROOT
    assert _entity_count(repo, LOCAL_COLLISION_NAME) > 0

    _host_remote_repository(repo)
    claim = settle_remote_checkout(
        adapter, host_label="laptop", root_path=COLLISION_ROOT, repository=REMOTE_URL
    )
    assert claim.project_id != local_id
    assert claim.host == "remote:laptop", "remote identity host starts with remote:"

    result = _remote_apply(
        adapter, repo, root, REMOTE_COLLISION_NAME, time.time_ns(), client_root=COLLISION_ROOT
    )
    assert result["applied"] is True
    assert result["project_id"] == claim.project_id
    assert result["project_id"] != local_id

    after_root = _project_root(repo, LOCAL_COLLISION_NAME)
    after_snapshot = _structure_snapshot(repo, LOCAL_COLLISION_NAME)
    assert after_root == before_root == COLLISION_ROOT, "local root binding untouched"
    assert after_snapshot == before_snapshot, "local nodes untouched by remote apply"
    assert _entity_count(repo, LOCAL_COLLISION_NAME) > 0


def test_collision_same_root_separate_projects_neo4j(test_neo4j_repo, tmp_path):
    _collision_same_root(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path)


def test_collision_same_root_separate_projects_falkor(falkor_repo, tmp_path):
    _collision_same_root(falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path)


# ---------------------------------------------------------------------------
# (4) Older observation after a newer one is refused as observation.stale_order
# ---------------------------------------------------------------------------


def _older_after_newer_is_stale(repo: Any, adapter: MemoryGraphAdapter, tmp_path: Path) -> None:
    root = _make_parity_repo(tmp_path / "parity-stale")
    newer_at = time.time_ns()
    newer = _remote_apply(adapter, repo, root, STALE_NAME, newer_at)
    assert newer["applied"] is True

    project_id = newer["project_id"]
    before = _structure_snapshot(repo, STALE_NAME)
    # The applied observation is recorded on the project identity, not the entity.
    stored_rows = repo.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) RETURN p.last_observation_at AS last",
        {"id": project_id},
    )
    assert int(stored_rows[0]["last"]) == newer_at

    older_at = newer_at - 1
    older = _remote_apply(adapter, repo, root, STALE_NAME, older_at)
    assert older["applied"] is False
    assert older["code"] == "observation.stale_order", older

    after = _structure_snapshot(repo, STALE_NAME)
    assert after == before, "the refused older observation left the graph equal to the newer"
    stored_rows = repo.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) RETURN p.last_observation_at AS last",
        {"id": project_id},
    )
    assert int(stored_rows[0]["last"]) == newer_at


def test_older_after_newer_is_stale_neo4j(test_neo4j_repo, tmp_path):
    _older_after_newer_is_stale(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path)


def test_older_after_newer_is_stale_falkor(falkor_repo, tmp_path):
    _older_after_newer_is_stale(falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path)


def _checkout_lifecycle(repo: Any, adapter: MemoryGraphAdapter, tmp_path: Path) -> None:
    """One operator, two dashboard checkouts, a fork and an ordinary rescan."""
    fork = "https://example.com/fork/dashboard.git"
    _host_remote_repository(repo)
    host_repository(repo, fork, hosted_by="p3b-test")
    roots = [tmp_path / folder / "dashboard" for folder in ("a", "b")]
    for root, symbol in zip(roots, ("left_only", "right_only"), strict=True):
        root.mkdir(parents=True)
        (root / "app.py").write_text(f"def {symbol}(): return 1\n", encoding="utf-8")
        (root / "keep.py").write_text("def keep(): return 2\n", encoding="utf-8")

    def publish(index: int, name: str, step: int, remote: str) -> dict[str, Any]:
        scan = scan_observation(roots[index])
        scan.indexed_repository = remote
        return apply_observation(
            adapter, decode_observation(encode_observation(scan)),
            host_label="laptop", root_path=f"/client/{index}/dashboard", name=name,
            scan_started_at=started + step, principal="tester", upload_id=f"upload-{step}",
        )

    def symbols(name: str) -> str:
        return json.dumps(adapter.query_structure(name, "symbols", path=""), default=str)

    started = time.time_ns()
    left = publish(0, "dashboard", 0, REMOTE_URL)
    assert left["applied"], left
    second_host = settle_remote_checkout(
        adapter, host_label="desktop", root_path="/client/0/dashboard", repository=REMOTE_URL
    )
    second_root = settle_remote_checkout(
        adapter, host_label="laptop", root_path="/worktree/dashboard", repository=REMOTE_URL
    )
    assert len({left["project_id"], second_host.project_id, second_root.project_id}) == 3
    before = _structure_snapshot(repo, "dashboard")
    collision = publish(1, "dashboard", 1, fork)
    assert collision["code"] == "observation.name_owned", collision
    assert _structure_snapshot(repo, "dashboard") == before
    right = publish(1, "dashboard-fork", 2, fork)
    assert right["applied"] and right["project_id"] != left["project_id"]
    assert "left_only" in symbols("dashboard") and "right_only" not in symbols("dashboard")
    other = _structure_snapshot(repo, "dashboard-fork")
    assert "right_only" in symbols("dashboard-fork") and "left_only" not in symbols("dashboard-fork")

    # A different origin cannot take over an existing binding, even when both are hosted.
    assert publish(0, "dashboard", 3, fork)["code"] == "observation.unhosted"
    assert _structure_snapshot(repo, "dashboard") == before
    (roots[0] / "app.py").unlink()
    updated = publish(0, "dashboard", 4, REMOTE_URL)
    assert updated["applied"] and updated["project_id"] == left["project_id"]
    assert "left_only" not in symbols("dashboard") and "keep" in symbols("dashboard")
    assert _structure_snapshot(repo, "dashboard-fork") == other

    unhost_repository(repo, REMOTE_URL)
    assert publish(0, "dashboard", 5, REMOTE_URL)["code"] == "observation.unhosted"
    assert _structure_snapshot(repo, "dashboard-fork") == other
    refreshed = publish(1, "dashboard-fork", 6, fork)
    assert refreshed["applied"] and refreshed["project_id"] == right["project_id"]
    assert "right_only" in symbols("dashboard-fork")


def test_checkout_lifecycle_neo4j(test_neo4j_repo, tmp_path: Path) -> None:
    _checkout_lifecycle(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), tmp_path)


def test_checkout_lifecycle_falkor(falkor_repo, tmp_path: Path) -> None:
    _checkout_lifecycle(falkor_repo, MemoryGraphAdapter(falkor_repo), tmp_path)
