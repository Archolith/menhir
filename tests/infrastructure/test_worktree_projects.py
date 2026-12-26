"""P2 -- a live linked Git worktree is ingested as its own project.

A worktree is a new directory like any clone: first ingest returns ``needs_decision``, an operator
``identity_action=new`` gives it its own ``:ProjectIdentity`` bound to its own directory, and the
fork rule (a name already recorded at another root is refused) keeps it off the primary's name.
Nothing here adopts, transfers or touches the primary's binding.

These tests build REAL checkouts with ``git worktree add`` (the topology classifier reads files, so
a mock would prove nothing about the shape) and drive ``scan_and_write_project`` against a graph
stub that records, per project id, what each write stored. The per-project prune itself is a
graph statement and cannot run offline; the offline lane proves what feeds it -- distinct ids,
distinct names, and each scan carrying only its own checkout's files. The Neo4j-backed variant at
the bottom (``--run-online``) runs the real writer and prune.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from menhir.domain.project_identity import ProjectIdentityRefused, ensure_scan_root_owns_identity
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.repo_topology import RootKind, classify_root

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

_IDENT = ("-c", "user.name=Test", "-c", "user.email=test@example.org")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *_IDENT, *args], cwd=str(cwd), check=True, capture_output=True, timeout=60,
    )


def _make_primary(parent: Path, name: str = "primary") -> Path:
    root = parent / name
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _add_worktree(primary: Path, path: Path, branch: str, only_file: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(primary, "worktree", "add", "-q", "-b", branch, str(path))
    (path / only_file).write_text(f"def {Path(only_file).stem}():\n    return 3\n", encoding="utf-8")
    _git(path, "add", only_file)
    _git(path, "commit", "-q", "-m", f"add {only_file}")
    return path


# ---------------------------------------------------------------------------
# Offline harness: scan_and_write_project over a recording graph stub
# ---------------------------------------------------------------------------

@pytest.fixture
def harness(monkeypatch, tmp_path):
    from menhir.core import ingest_guard
    from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
    import menhir.core.backend_runtime_data_ops_ingest as mod
    import menhir.core.backend_runtime_data_ops_structure as mod_structure

    monkeypatch.setattr(ingest_guard, "allowed_ingest_roots", lambda: [tmp_path])
    tier = {"value": "operator"}
    monkeypatch.setattr(mod, "get_request_tier", lambda: tier["value"])
    monkeypatch.setattr(mod_structure, "get_request_tier", lambda: tier["value"])
    errors: list[str] = []
    monkeypatch.setattr(mod, "_push_background_error", lambda sid, msg: errors.append(msg))
    monkeypatch.setattr(mod_structure, "_push_background_error", lambda sid, msg: errors.append(msg))

    stored: dict[str, dict] = {}      # project_id -> what the last write for it stored
    roots: dict[str, str] = {}        # project name -> root_path recorded at write
    binds: list[str] = []

    class _Neo4j:
        def execute(self, cypher, params=None):
            if "REMOVE p.publication_pending" in cypher:
                return [{"id": (params or {}).get("expected_project_id")}]
            if "MERGE (p:ProjectIdentity" in cypher:
                binds.append((params or {}).get("root_path"))
                return [{"bound_root": (params or {}).get("root_path"), "state": "bound"}]
            return []

    def _write(scan, session_id, user_id, **_kw):
        stored[scan.project_id] = {
            "name": scan.name,
            "root": scan.root_path,
            "files": sorted(f.rel_path for f in scan.files),
            "nested": sorted(n.rel_path for n in scan.nested_repos),
        }
        roots[scan.name] = scan.root_path
        return {}

    instance = RuntimeProviderDataOpsMixin()

    async def _off_loop(fn, *a, **kw):
        return fn(*a, **kw)

    instance._off_loop = _off_loop
    instance.built = SimpleNamespace(
        graph_adapter=SimpleNamespace(
            begin_structure_scan=lambda claim: 1,
            get_function_folders=lambda project_id: [],
            remote_structure_project_names=lambda: set(),
            get_scan_fingerprint=lambda name, **kw: None,
            get_project_root_path=lambda name: roots.get(name),
            get_structure_existing_names=lambda name, project_id: [],
            write_project_structure=_write,
            backend=build_graph_backend(_Neo4j()),
        )
    )

    def ingest(root: Path, **kwargs):
        async def _run():
            kwargs.setdefault("name", None)
            result = await instance.scan_and_write_project(
                str(root), force=True, session_id="s", user_id="u", **kwargs,
            )
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return result

        return asyncio.run(_run())

    return SimpleNamespace(
        ops=instance, ingest=ingest, stored=stored, roots=roots, errors=errors, binds=binds,
        tier=tier, tmp=tmp_path,
    )


def _ids_by_name(h) -> dict[str, str]:
    return {v["name"]: pid for pid, v in h.stored.items()}


@pytest.mark.unit
def test_a_primary_and_two_worktrees_are_three_projects_and_none_overwrites_another(harness):
    """A. Three ids, three names, and every rescan leaves the others' stored structure intact."""
    h = harness
    primary = _make_primary(h.tmp)
    wt1 = _add_worktree(primary, h.tmp / "trees" / "wt-one", "one", "only_one.py")
    wt2 = _add_worktree(primary, h.tmp / "trees" / "wt-two", "two", "only_two.py")

    for root in (primary, wt1, wt2):
        assert classify_root(root).may_scan
        result = h.ingest(root, identity_action="new")
        assert result.get("status") != "needs_decision"

    ids = _ids_by_name(h)
    assert set(ids) == {"primary", "wt-one", "wt-two"}
    assert len(set(ids.values())) == 3
    expect = {
        "primary": ["a.py", "b.py"],
        "wt-one": ["a.py", "b.py", "only_one.py"],
        "wt-two": ["a.py", "b.py", "only_two.py"],
    }
    for name, files in expect.items():
        assert [f for f in h.stored[ids[name]]["files"] if f.endswith(".py")] == files

    # Rescan each in turn: no write may touch another project's stored structure.
    # The graph stub holds no bindings, so a rescan continues the identity with `adopt <own id>`.
    for root in (wt1, primary, wt2, wt1):
        snapshot = {pid: dict(v) for pid, v in h.stored.items()}
        own = ids[Path(root).name]
        h.ingest(root, identity_action="adopt", adopt_project_id=own)
        for pid, value in snapshot.items():
            if pid != own:
                assert h.stored[pid] == value, f"rescanning {root} changed {value['name']}"
    assert _ids_by_name(h) == ids


@pytest.mark.unit
def test_an_agent_tier_first_ingest_of_a_worktree_needs_a_decision_and_mints_nothing(harness):
    """E. Same as a clone: no identity is minted without an operator action."""
    h = harness
    primary = _make_primary(h.tmp)
    wt = _add_worktree(primary, h.tmp / "trees" / "wt-agent", "agent", "x.py")
    h.tier["value"] = "agent"

    result = h.ingest(wt)

    assert result["status"] == "needs_decision"
    assert h.stored == {} and h.binds == []


@pytest.mark.unit
def test_removing_a_worktree_leaves_the_others_alone_and_the_removed_path_refuses(harness):
    """B (ingest half). The removed path is MISSING; the primary and the other worktree rescan."""
    h = harness
    primary = _make_primary(h.tmp)
    keep = _add_worktree(primary, h.tmp / "trees" / "keep", "keep", "keep.py")
    gone = _add_worktree(primary, h.tmp / "trees" / "gone", "gone", "gone.py")
    for root in (primary, keep, gone):
        h.ingest(root, identity_action="new")
    before = {pid: dict(v) for pid, v in h.stored.items()}

    _git(primary, "worktree", "remove", "--force", str(gone))
    assert classify_root(gone).kind is RootKind.MISSING
    with pytest.raises(ProjectIdentityRefused, match="cannot see"):
        h.ingest(gone, identity_action="new")
    assert h.stored == before

    ids = _ids_by_name(h)
    h.ingest(primary, identity_action="adopt", adopt_project_id=ids["primary"])
    h.ingest(keep, identity_action="adopt", adopt_project_id=ids["keep"])
    assert _ids_by_name(h) == ids
    assert h.stored[ids["gone"]] == before[ids["gone"]], "the removed worktree's rows were touched"


@pytest.mark.unit
def test_the_watcher_reports_a_removed_worktree_path_missing_and_deletes_nothing(tmp_path):
    """B (watcher half) and the watcher rescans a live worktree."""
    from menhir.services.scheduler_tasks import refresh_structure_graphs

    primary = _make_primary(tmp_path)
    live = _add_worktree(primary, tmp_path / "trees" / "live", "live", "live.py")
    gone = _add_worktree(primary, tmp_path / "trees" / "gone", "gone", "gone.py")
    for root, name in ((primary, "primary"), (live, "live"), (gone, "gone")):
        agent_dir = root / ".agent"
        agent_dir.mkdir(exist_ok=True)
        (agent_dir / "project-id").write_text(
            f'{{"schema": 1, "project_id": "id-{name}"}}', encoding="utf-8"
        )
    _git(primary, "worktree", "remove", "--force", str(gone))

    projects = [
        {"name": "primary", "root_path": str(primary)},
        {"name": "live", "root_path": str(live)},
        {"name": "gone", "root_path": str(gone)},
    ]
    writes: list[str] = []

    class _Neo4j:
        @staticmethod
        def execute(cypher, params=None):
            if "MATCH (p:ProjectIdentity)" in cypher and "RETURN p.project_id AS id, " in cypher:
                exclude = (params or {}).get("project_id")
                rows = [
                    {"id": f"id-{p['name']}", "root": p["root_path"], "root_key": None}
                    for p in projects
                ]
                return [r for r in rows if r["id"] != exclude]
            if "MERGE (p:ProjectIdentity" in cypher:
                return [{"bound_root": (params or {}).get("root_path"), "state": "bound",
                         "bound_host": (params or {}).get("host"),
                         "root_key": (params or {}).get("root_key")}]
            return []

    adapter = SimpleNamespace(
        backend=build_graph_backend(_Neo4j()),
        neo4j=_Neo4j(),
        list_structure_projects=lambda: projects,
        describe_active_writers=lambda project_id: [],
        remote_structure_project_names=lambda: set(),
        get_scan_fingerprint=lambda name, **kw: "old",
        begin_structure_scan=lambda claim: 1,
        get_function_folders=lambda project_id: [],
        refresh_indexed_binding=lambda *a, **k: False,
        write_project_structure=lambda scan, s, u, **kw: writes.append(scan.name) or {},
    )

    with patch(
        "menhir.services.scheduler_tasks_telemetry._PROJECT_INDEX_PATH", tmp_path / "idx.json"
    ), patch("menhir.infrastructure.project_scanner.ProjectScanner") as scanner:
        scanner.return_value.scan.side_effect = lambda root, name, **_: SimpleNamespace(
            name=name, scan_fingerprint="new"
        )
        result = asyncio.run(refresh_structure_graphs(adapter))

    by_project = {d["project"]: d["status"] for d in result["details"]}
    assert by_project["gone"] == "path_missing"
    assert sorted(writes) == ["live", "primary"]
    assert not any(str(v).startswith("identity_refused") for v in by_project.values())


@pytest.mark.unit
def test_a_worktree_sharing_the_primarys_basename_is_refused_without_a_name(harness):
    """C. The fork rule is unchanged: a basename recorded at another root needs a distinct name."""
    h = harness
    primary = _make_primary(h.tmp / "one", "app")
    wt = _add_worktree(primary, h.tmp / "two" / "app", "other", "w.py")
    h.ingest(primary, identity_action="new")

    with pytest.raises(ProjectIdentityRefused, match="already recorded at"):
        h.ingest(wt, identity_action="new")
    assert {v["name"] for v in h.stored.values()} == {"app"}
    only = next(iter(h.stored.values()))
    assert only["root"] == str(primary.resolve())

    h.ingest(wt, identity_action="new", name="app-wt")
    assert {v["name"] for v in h.stored.values()} == {"app", "app-wt"}


@pytest.mark.unit
def test_a_worktree_inside_the_primary_is_a_boundary_and_scans_on_its_own(harness):
    """D. The primary's scan does not descend into it; the worktree's own scan indexes its files.

    Current scanner behaviour: a nested worktree is a descent boundary but is NOT recorded as a
    ``NestedRepo`` (only independent clones are) -- asserted as it stands.
    """
    h = harness
    primary = _make_primary(h.tmp)
    inner = _add_worktree(primary, primary / "inner-trees" / "wt", "inner", "inner_only.py")

    h.ingest(primary, identity_action="new")
    h.ingest(inner, identity_action="new", name="inner-wt")
    ids = _ids_by_name(h)

    primary_files = h.stored[ids["primary"]]["files"]
    assert not any("inner_only" in f or "inner-trees" in f for f in primary_files)
    assert h.stored[ids["primary"]]["nested"] == []
    assert "inner_only.py" in h.stored[ids["inner-wt"]]["files"]


@pytest.mark.unit
def test_a_plain_copy_of_a_checkout_is_still_an_unbound_directory(harness):
    """G. A copy (including .git) is a new directory: it needs a decision, exactly as before."""
    h = harness
    primary = _make_primary(h.tmp / "orig")
    copy = h.tmp / "copy" / "primary-copy"
    shutil.copytree(primary, copy)
    assert classify_root(copy).kind is RootKind.CLONE
    h.tier["value"] = "agent"

    result = h.ingest(copy)

    assert result["status"] == "needs_decision"
    assert h.stored == {} and h.binds == []


# ---------------------------------------------------------------------------
# F. A root that changes kind between scan start and write stops the write
# ---------------------------------------------------------------------------

def _flip_after_first_call(monkeypatch, make_second):
    import menhir.infrastructure.repo_topology as topo

    real = topo.classify_root
    calls = {"n": 0}

    def flaky(root):
        calls["n"] += 1
        return real(root) if calls["n"] == 1 else make_second(root)

    monkeypatch.setattr(topo, "classify_root", flaky)
    return calls


@pytest.mark.unit
@pytest.mark.parametrize(
    "second_kind",
    [RootKind.WORKTREE, RootKind.SUBMODULE, RootKind.UNRESOLVABLE, RootKind.PLAIN],
)
def test_a_clone_changing_kind_during_the_scan_stops_the_write(harness, monkeypatch, second_kind):
    from menhir.infrastructure.repo_topology import RootTopology

    h = harness
    primary = _make_primary(h.tmp)
    calls = _flip_after_first_call(
        monkeypatch, lambda root: RootTopology(kind=second_kind, root=Path(root), detail="x")
    )

    h.ingest(primary, identity_action="new")

    assert calls["n"] >= 2
    assert h.stored == {}
    assert h.errors and "refused" in h.errors[0]


@pytest.mark.unit
@pytest.mark.parametrize("second_kind", [RootKind.SUBMODULE, RootKind.UNRESOLVABLE, RootKind.CLONE])
def test_a_worktree_changing_kind_during_the_scan_stops_the_write(harness, monkeypatch, second_kind):
    from menhir.infrastructure.repo_topology import RootTopology

    h = harness
    primary = _make_primary(h.tmp)
    wt = _add_worktree(primary, h.tmp / "trees" / "flip", "flip", "f.py")
    _flip_after_first_call(
        monkeypatch, lambda root: RootTopology(kind=second_kind, root=Path(root), detail="x")
    )

    h.ingest(wt, identity_action="new")

    assert h.stored == {}
    assert h.errors and "refused" in h.errors[0]


@pytest.mark.unit
def test_an_unchanged_worktree_still_writes_at_the_detached_recheck(harness):
    h = harness
    primary = _make_primary(h.tmp)
    wt = _add_worktree(primary, h.tmp / "trees" / "same", "same", "s.py")

    h.ingest(wt, identity_action="new")

    assert [v["name"] for v in h.stored.values()] == ["same"]
    assert h.errors == []


@pytest.mark.unit
def test_the_guard_refuses_a_kind_that_differs_from_the_one_expected(tmp_path):
    primary = _make_primary(tmp_path)
    wt = _add_worktree(primary, tmp_path / "trees" / "w", "w", "w.py")
    ensure_scan_root_owns_identity(
        topology=classify_root(wt), project_name="w", recorded_root_path=None, tier="agent",
        expected_kind=RootKind.WORKTREE,
    )
    with pytest.raises(ProjectIdentityRefused, match="was a clone when the scan started"):
        ensure_scan_root_owns_identity(
            topology=classify_root(wt), project_name="w", recorded_root_path=None, tier="agent",
            expected_kind=RootKind.CLONE,
        )


@pytest.mark.unit
def test_the_background_symbol_rescan_refuses_a_root_whose_kind_changed(harness):
    h = harness
    primary = _make_primary(h.tmp)
    asyncio.run(
        h.ops._background_symbol_rescan(
            str(primary), "primary", "s", "u", tier="operator", expected_kind=RootKind.PLAIN
        )
    )
    assert h.stored == {}


@pytest.mark.unit
def test_submodules_and_stale_worktrees_are_still_refused(tmp_path):
    primary = _make_primary(tmp_path)
    wt = _add_worktree(primary, tmp_path / "trees" / "stale", "stale", "z.py")
    shutil.rmtree(primary / ".git" / "worktrees")
    stale = classify_root(wt)
    assert stale.kind is RootKind.UNRESOLVABLE and not stale.may_scan
    with pytest.raises(ProjectIdentityRefused, match="not overridable"):
        ensure_scan_root_owns_identity(
            topology=stale, project_name="stale", recorded_root_path=None, tier="operator",
            force=True,
        )


# ---------------------------------------------------------------------------
# Repository key
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_remote_key_is_the_old_normalizer_and_the_alias_is_kept():
    from menhir.domain.repository_identity import remote_key
    from menhir.services.beacon_evidence import normalize_repository

    assert normalize_repository is remote_key
    same = {
        "https://github.com/Org/Shop.git",
        "git@github.com:org/shop",
        "ssh://git@github.com/org/shop/",
        "https://github.com:443/org/shop",
    }
    assert {remote_key(s) for s in same} == {"github.com/org/shop"}
    assert remote_key("") == ""
    assert remote_key("https://host:badport/x") == ""


# ---------------------------------------------------------------------------
# Online variant: the real writer and prune (skipped unless --run-online)
# ---------------------------------------------------------------------------

@pytest.mark.online
def test_online_three_checkouts_never_prune_each_other(tmp_path, test_neo4j_repo):
    """A against a real Neo4j: each project's file nodes survive the others' rescans."""
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
    from menhir.infrastructure.project_identity_binding import binding_host, root_key_for
    from menhir.infrastructure.project_scanner import ProjectScanner
    from menhir.infrastructure.structure_write_fence import IdentityClaim

    repo = test_neo4j_repo  # guarded shared fixture: per-worker CI database, refuses production
    adapter = MemoryGraphAdapter(repo)
    primary = _make_primary(tmp_path)
    roots = {
        f"p2-primary-{uuid.uuid4().hex[:8]}": primary,
        f"p2-one-{uuid.uuid4().hex[:8]}": _add_worktree(primary, tmp_path / "t" / "one", "one", "o.py"),
        f"p2-two-{uuid.uuid4().hex[:8]}": _add_worktree(primary, tmp_path / "t" / "two", "two", "t.py"),
    }
    claims: dict[str, IdentityClaim] = {}
    try:
        for name, root in roots.items():
            pid = str(uuid.uuid4())
            claims[name] = IdentityClaim(
                project_id=pid, root_key=root_key_for(str(root)), generation=1, host=binding_host(),
            )
            repo.execute(
                "CREATE (p:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host,"
                " root_key: $key, claim_generation: 1, canonical_root_path: $root})",
                {"id": pid, "host": binding_host(), "key": claims[name].root_key,
                 "root": str(root)},
            )

        def files(name):
            rows = repo.execute(
                "MATCH (n:Entity {structure_project: $n}) RETURN n.structure_path AS p ORDER BY p",
                {"n": name},
            )
            return [r["p"] for r in rows]

        def publish(name):
            scan = ProjectScanner().scan(str(roots[name]), name)
            scan.project_id = claims[name].project_id
            scan.identity_generation = 1
            scan.scan_generation = adapter.begin_structure_scan(claims[name])
            adapter.write_project_structure(scan, "s", "u")

        for name in roots:
            publish(name)
        baseline = {name: files(name) for name in roots}
        names = list(roots)
        assert all("a.py" in f for f in baseline.values())
        assert "o.py" in baseline[names[1]] and "o.py" not in baseline[names[0]]
        assert "t.py" in baseline[names[2]] and "t.py" not in baseline[names[1]]
        for name in list(roots) + list(roots):
            publish(name)
            assert {n: files(n) for n in roots} == baseline
    finally:
        for name, claim in claims.items():
            repo.execute("MATCH (n:Entity {structure_project: $n}) DETACH DELETE n", {"n": name})
            repo.execute("MATCH (p:ProjectIdentity {project_id: $i}) DETACH DELETE p",
                         {"i": claim.project_id})
