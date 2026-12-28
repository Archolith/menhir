"""Resolving nested repositories to the project bound at that folder.

Offline: a fake graph for `resolve_nested_repos`, and a fake transaction to prove
`write_project_structure` threads the resolution into the CONTAINS_REPO statement parameters.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.project_identity_binding import (
    NestedTarget,
    nested_links_wrong,
    resolve_nested_repos,
    root_key_for,
)
from menhir.infrastructure.project_scanner import NestedRepo, ProjectScanResult
from menhir.services.project_ingest import narrative_marker


class _RecordingStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return list(self.rows)


class _ForbiddenStore:
    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        raise AssertionError("resolve_nested_repos read without nested repositories")


def test_no_nested_repositories_takes_no_read() -> None:
    assert resolve_nested_repos(_ForbiddenStore(), "/srv/umbrella", [], host="h1") == {}


def test_resolution_matches_the_host_with_root_key_fallback() -> None:
    key_a = root_key_for("/srv/umbrella/apps/x")
    key_b = root_key_for("/srv/umbrella/packages/y")
    key_c = root_key_for("/srv/umbrella/vendor/z")
    store = _RecordingStore(
        [
            {
                "id": "child-a1",
                "root_key": None,
                "root": "/srv/umbrella/apps/x",
                "host": "h1",
                "structure_project": "Named",
            },
            {
                "id": "child-a2",
                "root_key": key_a,
                "root": "/srv/umbrella/apps/x",
                "host": "h2",
                "structure_project": "Remote",
            },
            {
                "id": "child-b",
                "root_key": key_b,
                "root": "/srv/umbrella/packages/y",
                "host": "h2",
                "structure_project": "Elsewhere",
            },
            {
                "id": "child-c",
                "root_key": key_c,
                "root": "/srv/umbrella/vendor/z",
                "host": "h1",
                "structure_project": None,
            },
        ]
    )

    resolved = resolve_nested_repos(
        store, "/srv/umbrella", ["apps/x", "packages/y", "vendor/z", "missing"], host="h1"
    )

    assert resolved == {
        "apps/x": NestedTarget("child-a1", "Named", ("child-a1", "child-a2")),
        "packages/y": NestedTarget(None, None, ("child-b",)),
        "vendor/z": NestedTarget("child-c", None, ("child-c",)),
        "missing": NestedTarget(None, None, ()),
    }
    assert len(store.calls) == 1
    query, params = store.calls[0]
    assert params == {}
    assert "coalesce(p.state, 'bound') <> 'superseded'" in query
    assert "OPTIONAL MATCH (row:Entity" in query


def _bound_row(project_id: str, root: str, host: str) -> dict[str, Any]:
    return {
        "id": project_id, "root_key": root_key_for(root), "root": root, "host": host,
        "structure_project": "child",
    }


def test_a_linked_folder_resolves_to_the_checkout_it_points_at(monkeypatch) -> None:
    from menhir.infrastructure import project_identity_binding as binding

    real = "/srv/elsewhere/utils"
    monkeypatch.setattr(binding.os.path, "realpath", lambda path: real)
    store = _RecordingStore([_bound_row("child-id", real, binding.binding_host())])

    local = resolve_nested_repos(
        store, "/srv/umbrella", ["utils"], host=binding.binding_host()
    )
    remote = resolve_nested_repos(store, "/srv/umbrella", ["utils"], host="remote:h1")

    assert local == {"utils": NestedTarget("child-id", "child", ("child-id",))}
    assert remote == {"utils": NestedTarget(None, None, ())}


@pytest.mark.parametrize("real_state", ["bound", "conflicted"])
def test_a_linked_folder_prefers_the_checkout_over_a_stale_identity_at_its_own_path(
    monkeypatch, real_state
) -> None:
    from menhir.infrastructure import project_identity_binding as binding

    host = binding.binding_host()
    real = "/srv/elsewhere/utils"
    monkeypatch.setattr(binding.os.path, "realpath", lambda path: real)
    stale = _bound_row("a-stale", "/srv/umbrella/utils", host)
    other_host = _bound_row("c-other-host", "/srv/umbrella/utils", "h2")
    checkout = {
        **_bound_row("b-checkout", real, host),
        "state": real_state,
        "structure_project": None,
    }
    store = _RecordingStore([stale, other_host, checkout])

    resolved = resolve_nested_repos(store, "/srv/umbrella", ["utils"], host=host)

    assert resolved == {
        "utils": NestedTarget("b-checkout", None, ("b-checkout", "c-other-host"))
    }


def test_a_bound_identity_wins_over_a_conflicted_one_at_the_same_folder() -> None:
    root = "/srv/umbrella/utils"
    conflicted = {**_bound_row("a-old", root, "h1"), "root_key": None, "state": "conflicted"}
    bound = {**_bound_row("b-new", root, "h1"), "state": "bound"}
    store = _RecordingStore([conflicted, bound])

    resolved = resolve_nested_repos(store, "/srv/umbrella", ["utils"], host="h1")

    assert resolved == {"utils": NestedTarget("b-new", "child", ("a-old", "b-new"))}


@pytest.mark.parametrize("real", ["/srv/team/umbrella", "/srv/team", "/"])
def test_a_link_back_to_the_umbrella_or_above_it_is_not_a_child(monkeypatch, real) -> None:
    from menhir.infrastructure import project_identity_binding as binding

    host = binding.binding_host()
    monkeypatch.setattr(binding.os.path, "realpath", lambda path: real)
    store = _RecordingStore([_bound_row("outer-id", real, host)])

    resolved = resolve_nested_repos(store, "/srv/team/umbrella", ["self"], host=host)

    assert resolved == {"self": NestedTarget(None, None, ())}


def test_a_link_to_a_sibling_whose_name_starts_like_the_umbrella_is_a_child(monkeypatch) -> None:
    from menhir.infrastructure import project_identity_binding as binding

    host = binding.binding_host()
    monkeypatch.setattr(binding.os.path, "realpath", lambda path: "/srv/umb")
    store = _RecordingStore([_bound_row("sibling-id", "/srv/umb", host)])

    resolved = resolve_nested_repos(store, "/srv/umbrella", ["umb"], host=host)

    assert resolved == {"umb": NestedTarget("sibling-id", "child", ("sibling-id",))}


def test_an_umbrella_at_the_filesystem_root_resolves_its_children() -> None:
    store = _RecordingStore([_bound_row("child-id", "/x", "h1")])

    resolved = resolve_nested_repos(store, "/", ["x"], host="h1")

    assert resolved == {"x": NestedTarget("child-id", "child", ("child-id",))}


class _FakeTx:
    cypher_engine = "neo4j"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "RETURN count(p) AS updated" in query:
            return [{"updated": 1}]
        return []


class _Store:
    cypher_engine = "neo4j"

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.tx = _FakeTx()
        self.reads: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.reads.append((query, dict(params or {})))
        return list(self.rows)

    def execute_write(self, work: Any) -> Any:
        return work(self.tx)


def test_write_project_structure_threads_resolution_into_statement_params(monkeypatch) -> None:
    import menhir.infrastructure.structure_write_fence as fence
    from menhir.infrastructure import structure_publication
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    monkeypatch.setattr(
        fence,
        "admit_structure_writer",
        lambda neo4j, *, label="", claim=None: SimpleNamespace(label=label, claim=claim),
    )
    monkeypatch.setattr(fence, "release_structure_writer", lambda neo4j, handle: None)
    monkeypatch.setattr(fence, "renew_structure_writer", lambda neo4j, handle, **_: handle)
    monkeypatch.setattr(fence, "lock_structure_project", lambda *args, **_: None)
    monkeypatch.setattr(structure_publication, "plan_folder_saves", lambda *args: None)

    child_root = "/srv/umbrella/apps/utils"
    store = _Store(
        [
            {
                "id": "child-id",
                "root_key": root_key_for(child_root),
                "root": child_root,
                "host": "remote:h1",
                "structure_project": "child-name",
            }
        ]
    )
    scan = ProjectScanResult(
        name="umbrella",
        root_path="/srv/umbrella",
        stack="python",
        description="",
        project_id="umbrella-id",
        identity_generation=1,
        scan_generation=1,
        nested_repos=[NestedRepo("apps/utils", "utils")],
    )

    Neo4jBackend(store).write_project_structure(scan, "s", "u", host="remote:h1")

    assert len(store.reads) == 1
    contains = [
        params
        for query, params in store.tx.calls
        if "MERGE (source)-[r:CONTAINS_REPO" in query
    ]
    assert len(contains) == 1
    params = contains[0]
    assert params["target_name"] == "utils"
    assert params["qualified_name"] == "umbrella/apps/utils"
    assert params["child_id"] == "child-id"
    assert params["same_root_ids"] == ["child-id"]
    assert params["resolved"] is True
    assert params["rel_path"] == "apps/utils"


# ---------------------------------------------------------------------------
# nested_links_wrong: the shared predicate
# ---------------------------------------------------------------------------


def test_predicate_with_no_targets_takes_no_read() -> None:
    assert nested_links_wrong(_ForbiddenStore(), "umbrella", {}) is False


def test_predicate_is_false_for_the_right_child_link() -> None:
    target = NestedTarget("child-1", "child", ("child-1",))
    store = _RecordingStore(
        [{"rel_path": "apps/utils", "child_id": "child-1", "target_bound": True}]
    )

    assert nested_links_wrong(store, "umbrella", {"apps/utils": target}) is False
    query, params = store.calls[0]
    assert params == {"umbrella": "umbrella"}
    assert "coalesce(bound.state, 'bound') <> 'superseded'" in query


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"rel_path": "apps/utils", "child_id": "other", "target_bound": True}],
        [
            {"rel_path": "apps/utils", "child_id": "child-1", "target_bound": True},
            {"rel_path": "apps/utils", "child_id": "other", "target_bound": False},
        ],
    ],
    ids=["missing", "misdirected", "duplicate-pointing-away"],
)
def test_predicate_finds_a_wrong_child_link(rows) -> None:
    target = NestedTarget("child-1", "child", ("child-1",))
    store = _RecordingStore(rows)

    assert nested_links_wrong(store, "umbrella", {"apps/utils": target}) is True


def test_predicate_finds_a_bound_link_outside_the_same_root() -> None:
    target = NestedTarget(None, None, ())
    store = _RecordingStore(
        [{"rel_path": "apps/utils", "child_id": "unrelated", "target_bound": True}]
    )

    assert nested_links_wrong(store, "umbrella", {"apps/utils": target}) is True


def test_predicate_accepts_an_unbound_placeholder_link() -> None:
    target = NestedTarget(None, None, ())
    store = _RecordingStore(
        [{"rel_path": "apps/utils", "child_id": "inferred", "target_bound": False}]
    )

    assert nested_links_wrong(store, "umbrella", {"apps/utils": target}) is False


# ---------------------------------------------------------------------------
# The four "nothing changed" skips must not hide a wrong nested-repo link
# ---------------------------------------------------------------------------


def _nested_scan() -> SimpleNamespace:
    return SimpleNamespace(
        name="umbrella",
        root_path="/srv/umbrella",
        project_id="umbrella-id",
        scan_fingerprint="fp-1",
        indexed_commit=None,
        indexed_repository=None,
        indexed_dirty=False,
        partial_index=False,
        capped_files=None,
        import_sources_unread=[],
        truncated_symbol_files=[],
        nested_repos=[NestedRepo("apps/utils", "utils")],
        directories=[],
        files=[],
        dependencies=[],
        endpoints=[],
        imports=[],
        test_edges=[],
        cross_project_refs=[],
        symbols=[],
        call_edges=[],
    )


def _ingest_skip_case(tmp_path: Path, monkeypatch, *, links_wrong: bool, marker: str | None = None):
    import menhir.core.backend_runtime_data_ops_ingest as mod
    import menhir.infrastructure.project_scanner as scanner_module
    import menhir.services.project_identity_service as identity_service
    from menhir.core import ingest_guard
    from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
    from menhir.infrastructure.structure_write_fence import IdentityClaim

    root = tmp_path / "umbrella"
    root.mkdir()
    calls: dict[str, list[Any]] = {"nested": [], "refresh": [], "write": []}

    def _nested(name, root_path, rel_paths, host):
        calls["nested"].append((name, root_path, rel_paths, host))
        return links_wrong

    def _refresh(*args, **kwargs):
        calls["refresh"].append((args, kwargs))
        return True

    def _write(scan, session_id, user_id, **kwargs):
        calls["write"].append(scan)
        return {"entities": 1, "edges": 0}

    adapter = SimpleNamespace(
        get_project_root_path=lambda name: str(root),
        get_structure_existing_names=lambda name, project_id: [],
        remote_structure_project_names=lambda: set(),
        begin_structure_scan=lambda claim: 1,
        get_scan_folders=lambda project_id: {"function_folders": [], "filled_folders": []},
        get_scan_fingerprint=lambda name, **kwargs: "fp-1",
        get_scan_narrative_marker=lambda name, **kwargs: marker,
        nested_links_wrong=_nested,
        refresh_indexed_binding=_refresh,
        write_project_structure=_write,
    )
    claim = IdentityClaim(
        project_id="umbrella-id", root_key=root_key_for(str(root)), generation=1,
        host="host-a",
    )
    monkeypatch.setattr(ingest_guard, "allowed_ingest_roots", lambda: [tmp_path])
    monkeypatch.setattr(mod, "get_request_tier", lambda: "operator")
    monkeypatch.setattr(mod, "build_project_narrative", lambda scan: "narrative")
    monkeypatch.setattr(mod, "memory_of", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_push_background_error", lambda sid, msg: None)
    monkeypatch.setattr(
        identity_service, "settle_project_identity", lambda *args, **kwargs: (claim, None)
    )

    class _Scanner:
        def scan(self, path, name, **_):
            return _nested_scan()

    monkeypatch.setattr(scanner_module, "ProjectScanner", _Scanner)
    instance = RuntimeProviderDataOpsMixin()

    async def _off_loop(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    instance._off_loop = _off_loop
    instance.built = SimpleNamespace(graph_adapter=adapter)

    async def _run():
        result = await instance.scan_and_write_project(
            str(root), name="umbrella", force=False, session_id="s", user_id="u",
            function_folders=[],
        )
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return result

    return asyncio.run(_run()), calls


def test_ingest_skip_holds_for_an_unchanged_umbrella_with_right_links(
    tmp_path, monkeypatch
) -> None:
    result, calls = _ingest_skip_case(tmp_path, monkeypatch, links_wrong=False)

    assert result["skipped"] is True
    assert len(calls["nested"]) == 1
    name, root_path, rel_paths, host = calls["nested"][0]
    assert (name, rel_paths, host) == ("umbrella", ["apps/utils"], "host-a")
    assert root_path
    assert len(calls["refresh"]) == 1
    assert calls["write"] == []


@pytest.mark.parametrize(
    ("text", "namespace", "returned"),
    [("narrative", None, "narrative"), ("older wording", None, ""), ("narrative", "other", "")],
    ids=["same", "wording-changed", "other-namespace"],
)
def test_a_skipped_scan_returns_only_the_narrative_the_writing_scan_was_to_save(
    tmp_path, monkeypatch, text, namespace, returned
) -> None:
    """That run may have ended before its narrative was queued (#1810)."""
    result, _calls = _ingest_skip_case(
        tmp_path, monkeypatch, links_wrong=False, marker=narrative_marker(text, namespace)
    )

    assert result["skipped"] is True
    assert result["narrative"] == returned


def test_ingest_writes_an_unchanged_umbrella_whose_nested_link_is_wrong(
    tmp_path, monkeypatch
) -> None:
    result, calls = _ingest_skip_case(tmp_path, monkeypatch, links_wrong=True)

    assert result["skipped"] is False
    assert len(calls["write"]) == 1
    assert calls["refresh"] == []


class _ApplyAdapter:
    """Recording adapter for apply_observation, with no hosted-checkout logic."""

    def __init__(self, *, links_wrong: bool) -> None:
        self.links_wrong = links_wrong
        self.nested_calls: list[tuple[str, str, list[str], str]] = []
        self.refresh_calls: list[Any] = []
        self.write_calls: list[Any] = []

    def begin_structure_scan(self, claim) -> int:
        return 5

    def get_scan_fingerprint(self, name: str, *, project_id: str | None = None):
        return "fp-1"

    def nested_links_wrong(self, project_name, root_path, rel_paths, host) -> bool:
        self.nested_calls.append((project_name, root_path, rel_paths, host))
        return self.links_wrong

    def refresh_indexed_binding(self, *args, **kwargs) -> bool:
        self.refresh_calls.append((args, kwargs))
        return True

    def write_project_structure(self, scan, session_id, user_id, **kwargs):
        self.write_calls.append(scan)
        return {"entities": 2, "edges": 1}


def _apply_skip_case(monkeypatch, *, links_wrong: bool):
    import menhir.services.observation_apply as mod
    from menhir.infrastructure.structure_write_fence import IdentityClaim
    from menhir.snapshot.observation import encode_observation

    claim = IdentityClaim(
        project_id="umbrella-id", root_key=root_key_for("/srv/umbrella"), generation=7,
        host="remote:laptop",
    )
    monkeypatch.setattr(mod, "settle_remote_checkout", lambda *args, **kwargs: claim)
    base = _nested_scan()
    scan = ProjectScanResult(
        name="umbrella",
        root_path="/srv/umbrella",
        stack="python",
        description="",
        directories=[],
        files=[],
        nested_repos=base.nested_repos,
        scan_fingerprint="fp-1",
        files_discovered=0,
        files_eligible=0,
        files_indexed=0,
        symbols=[],
        call_edges=[],
        import_sources_unread=[],
        truncated_symbol_files=[],
        omitted_files=0,
    )
    observation = json.loads(encode_observation(scan))
    adapter = _ApplyAdapter(links_wrong=links_wrong)
    result = mod.apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/umbrella",
        name="umbrella",
        scan_started_at=99,
        principal="alice",
        upload_id="up-1",
    )
    return result, adapter


def test_observation_skip_holds_for_an_unchanged_umbrella_with_right_links(
    monkeypatch,
) -> None:
    result, adapter = _apply_skip_case(monkeypatch, links_wrong=False)

    assert result["outcome"] == "skipped"
    assert adapter.nested_calls == [
        ("umbrella", "/srv/umbrella", ["apps/utils"], "remote:laptop")
    ]
    assert len(adapter.refresh_calls) == 1
    assert adapter.write_calls == []


def test_observation_writes_an_unchanged_umbrella_whose_nested_link_is_wrong(
    monkeypatch,
) -> None:
    result, adapter = _apply_skip_case(monkeypatch, links_wrong=True)

    assert result["outcome"] == "written"
    assert len(adapter.write_calls) == 1
    assert adapter.refresh_calls == []


class _WatcherAdapter:
    def __init__(self, root: Path, *, links_wrong: bool) -> None:
        self.root = root
        self.links_wrong = links_wrong
        self.nested_calls: list[tuple[str, str, list[str], str]] = []
        self.refresh_calls: list[Any] = []
        self.write_calls: list[str] = []

    def list_structure_projects(self):
        return [{"name": "umbrella", "root_path": str(self.root)}]

    def remote_structure_project_names(self):
        return set()

    def describe_active_writers(self, project_id):
        return []

    def get_scan_folders(self, project_id):
        return {}

    def begin_structure_scan(self, claim):
        return 1

    def get_scan_fingerprint(self, name, *, project_id=None):
        return "fp-1"

    def nested_links_wrong(self, project_name, root_path, rel_paths, host):
        self.nested_calls.append((project_name, root_path, rel_paths, host))
        return self.links_wrong

    def refresh_indexed_binding(self, *args, **kwargs):
        self.refresh_calls.append(args)
        return True

    def write_project_structure(self, scan, session_id, user_id, **kwargs):
        self.write_calls.append(scan.name)
        return {"entities": 1, "edges": 0}


def _watcher_skip_case(tmp_path: Path, monkeypatch, *, links_wrong: bool):
    import menhir.infrastructure.project_scanner as scanner_module
    import menhir.services.project_identity_service as identity_service
    import menhir.services.scheduler_tasks_structure as mod
    from menhir.infrastructure import scan_memory
    from menhir.infrastructure.structure_write_fence import IdentityClaim

    root = tmp_path / "umbrella"
    root.mkdir()
    adapter = _WatcherAdapter(root, links_wrong=links_wrong)
    claim = IdentityClaim(
        project_id="umbrella-id", root_key=root_key_for(str(root)), generation=1,
        host="host-a",
    )
    monkeypatch.setattr(
        identity_service, "settle_project_identity", lambda *args, **kwargs: (claim, None)
    )
    monkeypatch.setattr(mod, "_write_project_index", lambda projects: None)
    monkeypatch.setattr(scan_memory, "memory_of", lambda *args, **kwargs: None)

    class _Scanner:
        def scan(self, root_path, name, **_):
            return _nested_scan()

    monkeypatch.setattr(scanner_module, "ProjectScanner", _Scanner)
    result = asyncio.run(mod.refresh_structure_graphs(adapter))
    return result, adapter


def test_watcher_skip_holds_for_an_unchanged_umbrella_with_right_links(
    tmp_path, monkeypatch
) -> None:
    result, adapter = _watcher_skip_case(tmp_path, monkeypatch, links_wrong=False)

    assert (result["skipped"], result["scanned"]) == (1, 0)
    assert adapter.nested_calls == [
        ("umbrella", "/srv/umbrella", ["apps/utils"], "host-a")
    ]
    assert len(adapter.refresh_calls) == 1
    assert adapter.write_calls == []


def test_watcher_writes_an_unchanged_umbrella_whose_nested_link_is_wrong(
    tmp_path, monkeypatch
) -> None:
    result, adapter = _watcher_skip_case(tmp_path, monkeypatch, links_wrong=True)

    assert (result["skipped"], result["scanned"]) == (0, 1)
    assert adapter.write_calls == ["umbrella"]
    assert adapter.refresh_calls == []


def test_a_failed_link_check_does_not_stop_the_sweep(tmp_path, monkeypatch) -> None:
    def _fail(self, *args):
        raise RuntimeError("query timed out")

    monkeypatch.setattr(_WatcherAdapter, "nested_links_wrong", _fail)
    result, adapter = _watcher_skip_case(tmp_path, monkeypatch, links_wrong=False)

    assert (result["errors"], result["skipped"], result["scanned"]) == (1, 0, 0)
    assert adapter.write_calls == []


class _PlanStore:
    """Fake StructureGraphWriter for plan_folder_saves, recording what the save writes."""

    def __init__(self, project_digest: str, link_rows: list[dict[str, Any]]) -> None:
        self.project_digest = project_digest
        self.neo4j = _RecordingStore(link_rows)
        self.other_calls: list[dict[str, Any]] = []
        self.digests_set: list[str] = []

    def saved_by_folder(self, name: str) -> bool:
        return True

    def stored_files_and_folders(self, name: str, project_id: str | None):
        return [{"path": ".", "role": "project", "project_digest": self.project_digest}]

    def rows_to_adopt(self, name: str, project_id: str | None):
        return []

    def stored_symbol_counts(self, name: str, project_id: str | None, paths):
        return {}

    def stored_symbol_paths(self, name: str, project_id: str | None, paths):
        return set()

    def adopt_rows(self, name: str, project_id: str | None) -> None:
        return None

    def merge_project_entity(self, scan, **stamps) -> None:
        return None

    def open_folder_save(self, scan, total: int) -> None:
        return None

    def write_other_projects(self, scan, **kwargs) -> int:
        self.other_calls.append(kwargs)
        return 1

    def delete_role_not_in(self, *args, **kwargs) -> int:
        return 0

    def set_project_rows_digest(self, name: str, digest: str) -> None:
        self.digests_set.append(digest)

    def collect_removed_files(self, name: str, project_id: str | None) -> None:
        return None

    def complete_project(self, scan) -> None:
        return None

    def mark_folders_saved(self, scan) -> None:
        return None


def _plan_and_apply(store: _PlanStore, nested_targets: dict[str, NestedTarget]):
    from menhir.infrastructure.structure_publication import plan_folder_saves

    scan = _nested_scan()
    steps = plan_folder_saves(store, scan, "s", "u", nested_targets)
    assert steps is not None
    for step in steps:
        step.apply(store)
    return steps


def test_project_rows_digest_skip_holds_for_right_nested_links() -> None:
    targets = {"apps/utils": NestedTarget(None, None, ())}
    first = _PlanStore("", [])
    _plan_and_apply(first, targets)
    digest = first.digests_set[0]
    assert first.neo4j.calls == []

    right = _PlanStore(
        digest, [{"rel_path": "apps/utils", "child_id": "inferred", "target_bound": False}]
    )
    _plan_and_apply(right, targets)

    assert len(right.neo4j.calls) == 1
    assert right.neo4j.calls[0][1] == {"umbrella": "umbrella"}
    assert right.other_calls == []
    assert right.digests_set == []


def test_project_rows_digest_writes_when_a_nested_link_is_wrong() -> None:
    targets = {"apps/utils": NestedTarget(None, None, ())}
    first = _PlanStore("", [])
    _plan_and_apply(first, targets)
    digest = first.digests_set[0]

    wrong = _PlanStore(
        digest, [{"rel_path": "apps/utils", "child_id": "unrelated", "target_bound": True}]
    )
    _plan_and_apply(wrong, targets)

    assert len(wrong.neo4j.calls) == 1
    assert len(wrong.other_calls) == 1
    assert wrong.other_calls[0]["nested_targets"] == targets
    assert len(wrong.digests_set) == 1


class _EmptyRepo:
    """A repository with no store: every read answers no rows."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return []


def test_publication_statement_threads_nested_target_into_contains_repo() -> None:
    """Offline: the composed FalkorDB command links the umbrella to its resolved child."""
    from menhir.infrastructure.falkor_structure_publication import project_publication_statement
    from menhir.infrastructure.structure_write_fence import IdentityClaim

    root = "/srv/umbrella"
    claim = IdentityClaim(
        project_id="umbrella-id",
        root_key=root_key_for(root),
        generation=1,
        host="host-a",
    )
    scan = ProjectScanResult(
        name="umbrella",
        root_path=root,
        stack="python",
        description="",
        project_id="umbrella-id",
        identity_generation=1,
        scan_generation=1,
        scan_fingerprint="fp-1",
        nested_repos=[NestedRepo("apps/child", "child")],
    )
    targets = {"apps/child": NestedTarget("child-id", "child-name", ("child-id",))}

    statement, params = project_publication_statement(
        _EmptyRepo(), claim, scan, "session", "user", nested_targets=targets
    )

    assert "CONTAINS_REPO" in statement
    contains = [
        value
        for value in params.values()
        if isinstance(value, dict) and value.get("rel_path") == "apps/child"
    ]
    assert len(contains) == 1
    assert contains[0]["child_id"] == "child-id"
    assert contains[0]["same_root_ids"] == ["child-id"]
    assert contains[0]["resolved"] is True
    assert contains[0]["qualified_name"] == "umbrella/apps/child"
    assert contains[0]["qualified_project_id"] == "720852f2-4208-5a54-97b7-197f1dfe3e86"
