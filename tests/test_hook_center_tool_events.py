"""Hook Center / tool-event capture v0 — deterministic dirty/stale marking + the file-event hook.

No live Neo4j / server: a FakeNeo4j records routed queries, and the hook is exercised as pure
functions. Proves: normalized events mark the affected structure-file node dirty; a memory anchored
BEFORE the change is detectable as stale; delete/rename don't crash; the hook fails open and uploads
NO file content.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

from menhir.infrastructure.tool_event_repository import ToolEventRepository, affected_paths


class FakeNeo4j:
    """Routes an executed cypher string to canned rows by substring; records every call + params."""

    def __init__(self, routes=None, default=None):
        self.routes = routes or []
        self.default = [] if default is None else default
        self.executed: list[tuple[str, dict]] = []

    def execute(self, query, params=None):
        self.executed.append((query, params or {}))
        for sub, rows in self.routes:
            if sub in query:
                return rows
        return self.default


def _load_hook():
    path = Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "menhir_file_event.py"
    spec = importlib.util.spec_from_file_location("menhir_file_event", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ----------------------------------------------------------------------------- affected_paths


@pytest.mark.unit
def test_affected_paths_rename_marks_both():
    assert affected_paths("new.py", "old.py", "rename") == ["new.py", "old.py"]
    assert affected_paths("foo.py", "old.py", "edit") == ["foo.py"]      # non-rename ignores old_path
    assert affected_paths("foo.py", None, "delete") == ["foo.py"]
    assert affected_paths("", None, "edit") == []


# ----------------------------------------------------------------------------- repo: dirty marking


@pytest.mark.unit
def test_record_file_event_marks_matching_file_dirty():
    fake = FakeNeo4j(routes=[("SET f.structure_dirty = true", [{"matched": 1}])])
    out = ToolEventRepository(fake).record_file_event(
        path="src/foo.py", operation="edit", project="menhir", after_hash="abc", mtime="2026-07-08")
    assert out == {"accepted": True, "matched": 1, "marked_dirty": True, "paths": ["src/foo.py"],
                   "project_fallback_used": False, "matched_project": "menhir"}
    q, params = fake.executed[-1]
    assert params["paths"] == ["src/foo.py"] and params["project"] == "menhir"
    assert params["after_hash"] == "abc" and params["op"] == "edit"


@pytest.mark.unit
def test_record_file_event_no_matching_file_is_accepted_not_dirty():
    # a file not (yet) in the structure graph -> accepted, matched 0, no error (v0 fail-safe).
    fake = FakeNeo4j(default=[{"matched": 0}])
    out = ToolEventRepository(fake).record_file_event(path="src/never_scanned.py")
    assert out["accepted"] is True and out["matched"] == 0 and out["marked_dirty"] is False


@pytest.mark.unit
def test_record_file_event_rename_marks_both_paths():
    fake = FakeNeo4j(routes=[("SET f.structure_dirty = true", [{"matched": 2}])])
    out = ToolEventRepository(fake).record_file_event(
        path="src/new.py", old_path="src/old.py", operation="rename")
    assert out["paths"] == ["src/new.py", "src/old.py"] and out["marked_dirty"] is True


@pytest.mark.unit
def test_record_file_event_delete_does_not_crash():
    fake = FakeNeo4j(routes=[("SET f.structure_dirty = true", [{"matched": 1}])])
    out = ToolEventRepository(fake).record_file_event(path="src/gone.py", operation="delete")
    assert out["accepted"] is True and out["paths"] == ["src/gone.py"]


@pytest.mark.unit
def test_record_file_event_requires_path_and_valid_operation():
    repo = ToolEventRepository(FakeNeo4j())
    with pytest.raises(ValueError):
        repo.record_file_event(path="   ")
    with pytest.raises(ValueError):
        repo.record_file_event(path="x.py", operation="frobnicate")


@pytest.mark.unit
def test_record_file_event_stores_no_content():
    # the params sent to neo4j must never carry file content — only path/hash/mtime/op provenance.
    fake = FakeNeo4j(routes=[("SET f.structure_dirty = true", [{"matched": 1}])])
    ToolEventRepository(fake).record_file_event(path="src/foo.py", after_hash="deadbeef")
    _q, params = fake.executed[-1]
    assert set(params) == {"paths", "project", "op", "after_hash", "mtime", "source_client"}
    assert "content" not in params and "text" not in params and "body" not in params


# ----------------------------------------------------------------------------- repo: stale detection


# ----------------------------------------------------------------------------- repo: project-scope fallback (Issue 2)


@pytest.mark.unit
def test_record_file_event_project_match_no_fallback():
    fake = FakeNeo4j(routes=[("SET f.structure_dirty = true", [{"matched": 1}])])
    out = ToolEventRepository(fake).record_file_event(
        path="src/foo.py", operation="edit", project="menhir")
    assert out["matched"] == 1 and out["marked_dirty"] is True
    assert out["project_fallback_used"] is False
    _q, params = fake.executed[-1]
    assert params["project"] == "menhir"  # only one call, scoped


@pytest.mark.unit
def test_record_file_event_project_mismatch_fallback():
    # first call (project-scoped) -> 0 matched; fallback (path-only) -> 1 matched
    calls = iter([
        [{"matched": 0}],   # project-scoped
        [{"matched": 1}],   # path-only fallback
    ])
    def _side_effect(*a, **kw):
        return next(calls)
    fake = FakeNeo4j()
    fake.execute = _side_effect
    out = ToolEventRepository(fake).record_file_event(
        path="src/foo.py", operation="edit", project="wrong-project")
    assert out["matched"] == 1 and out["marked_dirty"] is True
    assert out["project_fallback_used"] is True


@pytest.mark.unit
def test_record_file_event_project_mismatch_no_path_match():
    calls = iter([
        [{"matched": 0}],   # project-scoped
        [{"matched": 0}],   # path-only fallback also misses
    ])
    def _side_effect(*a, **kw):
        return next(calls)
    fake = FakeNeo4j()
    fake.execute = _side_effect
    out = ToolEventRepository(fake).record_file_event(
        path="src/unknown.py", operation="write", project="wrong-project")
    assert out["accepted"] is True and out["matched"] == 0
    assert out["marked_dirty"] is False
    assert out["project_fallback_used"] is True


@pytest.mark.unit
def test_record_file_event_rename_project_mismatch_fallback():
    """rename: both affected paths should fallback correctly."""
    calls = iter([
        [{"matched": 0}],   # project-scoped (both paths)
        [{"matched": 2}],   # path-only fallback matches both
    ])
    def _side_effect(*a, **kw):
        return next(calls)
    fake = FakeNeo4j()
    fake.execute = _side_effect
    out = ToolEventRepository(fake).record_file_event(
        path="src/new.py", old_path="src/old.py", operation="rename",
        project="wrong-project")
    assert out["matched"] == 2 and out["marked_dirty"] is True
    assert out["project_fallback_used"] is True


# ----------------------------------------------------------------------------- repo: stale detection


@pytest.mark.unit
def test_stale_anchored_memories_detects_anchor_older_than_change():
    fake = FakeNeo4j(routes=[("f.dirty_at > a.created_at",
                              [{"memory_uuid": "m1", "name": "foo behavior", "project": "menhir",
                                "path": "src/foo.py", "dirty_at": "2026-07-08T10:00:00Z",
                                "anchored_at": "2026-07-01T00:00:00Z", "operation": "edit"}])])
    stale = ToolEventRepository(fake).stale_anchored_memories(project="menhir")
    assert len(stale) == 1 and stale[0]["memory_uuid"] == "m1"
    q, _ = fake.executed[-1]
    # the staleness predicate is the change-after-anchor comparison.
    assert "f.dirty_at > a.created_at" in q and "ANCHORED_TO" in q


@pytest.mark.unit
def test_stale_detection_accepts_a_retired_file_row():
    """#910: a deleted file keeps its row (role 'removed_file') while a memory links to it, so a
    memory anchored before the deletion is still stale. The role test rides the existing WHERE."""
    fake = FakeNeo4j()
    ToolEventRepository(fake).stale_anchored_memories(project="menhir")
    query = fake.executed[-1][0]
    assert "f.structure_role IN ['file', 'entrypoint', 'config', 'test', 'document', 'directory', 'removed_file']" in query
    assert "f:Entity {structure_role" not in query


@pytest.mark.unit
def test_dirty_reads_stay_role_file_only():
    """The dirty side reports work a real file needs: a retired row is never part of it."""
    fake = FakeNeo4j()
    repo = ToolEventRepository(fake)
    repo.list_dirty_files(project="menhir")
    repo.clear_file_dirty(path="src/foo.py", project="menhir")
    assert len(fake.executed) == 2
    for query, _params in fake.executed:
        assert "structure_role: 'file'" in query
        assert "removed_file" not in query


@pytest.mark.unit
def test_list_dirty_files_and_clear():
    fake = FakeNeo4j(routes=[("RETURN f.structure_project AS project, f.structure_path AS path",
                              [{"project": "menhir", "path": "src/foo.py",
                                "dirty_at": "t", "operation": "edit", "source_client": "claude_code"}]),
                             ("REMOVE f.structure_dirty", [{"cleared": 1}])])
    repo = ToolEventRepository(fake)
    assert repo.list_dirty_files(project="menhir")[0]["path"] == "src/foo.py"
    assert repo.clear_file_dirty(path="src/foo.py", project="menhir") == 1


@pytest.mark.unit
def test_dirty_stats_counts_without_diagnostic_list_limits():
    fake = FakeNeo4j(routes=[
        ("RETURN dirty_files, stale_anchors", [{"dirty_files": 1200, "stale_anchors": 1300}]),
    ])

    stats = ToolEventRepository(fake).dirty_stats(project="menhir", namespace="work")

    assert stats == {"dirty_files": 1200, "stale_anchors": 1300}
    [(query, params)] = fake.executed
    assert "LIMIT" not in query.upper()
    assert params["project"] == "menhir"
    assert params["tenant_namespaces"] == ["work"]


# ----------------------------------------------------------------------------- hook normalization


@pytest.mark.unit
def test_hook_normalizes_claude_edit_event():
    hook = _load_hook()
    ev = hook.normalize_event({"tool_name": "Edit", "tool_input": {"file_path": "src/foo.py"},
                               "session_id": "s1", "transcript_path": "/t.jsonl"})
    assert ev is not None
    assert ev["event_type"] == "file_changed" and ev["operation"] == "edit"
    assert ev["path"] == "src/foo.py" and ev["source_client"] == "claude_code"
    assert "content" not in ev and "text" not in ev  # never a content field


@pytest.mark.unit
def test_hook_normalizes_codex_write_and_rename():
    hook = _load_hook()
    w = hook.normalize_event({"tool": "Write", "input": {"path": "src/bar.py"},
                              "workspace_root": "/repo"})
    assert w["operation"] == "write" and w["source_client"] == "codex"
    mv = hook.normalize_event({"tool_name": "move", "tool_input": {"path": "src/new.py",
                                                                   "old_path": "src/old.py"}})
    assert mv["operation"] == "rename" and mv["old_path"] == "src/old.py"


@pytest.mark.unit
def test_hook_ignores_non_file_tools_and_missing_path():
    hook = _load_hook()
    assert hook.normalize_event({"tool_name": "Bash", "tool_input": {"command": "ls"}}) is None
    assert hook.normalize_event({"tool_name": "Edit", "tool_input": {}}) is None
    assert hook.normalize_event({}) is None
    assert hook.normalize_event("not a dict") is None


@pytest.mark.unit
def test_hook_delete_event_sends_no_hash_and_does_not_read_file():
    hook = _load_hook()
    ev = hook.normalize_event({"tool_name": "delete", "tool_input": {"file_path": "src/gone.py"}})
    assert ev["operation"] == "delete" and ev["after_hash"] is None and ev["mtime"] is None


@pytest.mark.unit
def test_hook_normalizes_absolute_path_under_project_root(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "Edit",
                               "tool_input": {"file_path": "/repo/src/foo.py"},
                               "cwd": "/repo"})
    assert ev["path"] == "src/foo.py"
    assert "content" not in ev


@pytest.mark.unit
def test_hook_keeps_relative_path_as_is(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "Write",
                               "tool_input": {"path": "src/bar.py"},
                               "cwd": "/repo"})
    assert ev["path"] == "src/bar.py"


@pytest.mark.unit
def test_hook_normalizes_rename_both_paths(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "move",
                               "tool_input": {"path": "/repo/src/new.py",
                                              "old_path": "/repo/src/old.py"},
                               "cwd": "/repo"})
    assert ev["path"] == "src/new.py"
    assert ev["old_path"] == "src/old.py"


@pytest.mark.unit
def test_hook_outside_project_absolute_path_does_not_crash(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "Edit",
                               "tool_input": {"file_path": "/other/lib.py"},
                               "cwd": "/other"})
    assert ev["path"] == "/other/lib.py"  # unchanged, outside repo


@pytest.mark.unit
def test_hook_stores_original_path_in_metadata_when_normalized(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "Edit",
                               "tool_input": {"file_path": "/repo/src/data.py"},
                               "cwd": "/repo"})
    assert ev["path"] == "src/data.py"
    assert ev["metadata"]["original_path"] == "/repo/src/data.py"


@pytest.mark.unit
def test_hook_no_original_path_metadata_when_already_relative(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *a, **kw: "/repo")
    ev = hook.normalize_event({"tool_name": "Edit",
                               "tool_input": {"file_path": "src/data.py"},
                               "cwd": "/repo"})
    assert ev["path"] == "src/data.py"
    assert "original_path" not in ev["metadata"]


@pytest.mark.unit
def test_hook_repository_identity_prefers_environment(monkeypatch):
    hook = _load_hook()
    calls = []

    def _git_probe(args, cwd):
        calls.append((args, cwd))
        if args == ["rev-parse", "--show-toplevel"]:
            return "/worktrees/menhir-feature"
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return "feature"
        if args == ["rev-parse", "--short", "HEAD"]:
            return "abc1234"
        return "configured-name"

    monkeypatch.setattr(hook, "git_probe", _git_probe)
    monkeypatch.setenv("MENHIR_ARTIFACT_RECONCILE_REPOSITORY", "  menhir  ")
    ev = hook.normalize_event({"tool_name": "Edit", "tool_input": {"path": "src/a.py"},
                               "cwd": "/worktrees/menhir-feature"})
    assert ev["repository"] == "menhir"
    assert not any(args[:2] == ["config", "--local"] for args, _cwd in calls)


@pytest.mark.unit
def test_hook_repository_identity_falls_back_to_local_git_config(monkeypatch):
    hook = _load_hook()

    def _git_probe(args, _cwd):
        if args == ["rev-parse", "--show-toplevel"]:
            return "/worktrees/menhir-feature"
        if args == ["config", "--local", "--get", "menhir.artifactRepository"]:
            return "  menhir  "
        return None

    monkeypatch.setattr(hook, "git_probe", _git_probe)
    monkeypatch.setenv("MENHIR_ARTIFACT_RECONCILE_REPOSITORY", "   ")
    ev = hook.normalize_event({"tool_name": "Write", "tool_input": {"path": "src/a.py"},
                               "cwd": "/worktrees/menhir-feature"})
    assert ev["project_root"] == "/worktrees/menhir-feature"
    assert ev["repository"] == "menhir"


@pytest.mark.unit
def test_hook_repository_identity_is_none_when_config_is_unavailable(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr(hook, "git_probe", lambda *_args, **_kwargs: None)
    monkeypatch.delenv("MENHIR_ARTIFACT_RECONCILE_REPOSITORY", raising=False)
    ev = hook.normalize_event({"tool_name": "Edit", "tool_input": {"path": "src/a.py"}})
    assert ev["repository"] is None


@pytest.mark.unit
def test_hook_fails_open_when_menhir_unreachable(tmp_path, monkeypatch):
    monkeypatch.setenv("MENHIR_TURN_HOOK_LOG", str(tmp_path / "hook.log"))
    hook = _load_hook()
    ok = hook.post_event({"path": "src/foo.py", "operation": "edit", "source_client": "claude_code"},
                         url="http://127.0.0.1:9/tool-events", timeout=1.0)
    assert ok is False
    entry = json.loads((tmp_path / "hook.log").read_text().strip())
    # the failure log records the path length, never file content.
    assert "content" not in entry and entry["source_client"] == "claude_code"


@pytest.mark.unit
def test_hook_main_fails_open_on_malformed_stdin(monkeypatch):
    hook = _load_hook()
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    monkeypatch.setattr("sys.argv", ["menhir_file_event.py"])
    assert hook.main() == 0


@pytest.mark.unit
def test_hook_dry_run_reports_no_content_upload(monkeypatch, capsys):
    hook = _load_hook()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"tool_name": "Edit", "tool_input": {"file_path": "src/foo.py"}})))
    monkeypatch.setattr("sys.argv", ["menhir_file_event.py", "--dry-run"])
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["would_send"] is True and out["content_uploaded"] is False


# ----------------------------------------------------------------------------- endpoint (POST /api/tool-events)


def _client(record_file_event=None, list_dirty=None, stale=None, dirty_stats=None):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api.routes import router

    adapter = SimpleNamespace(
        record_file_event=record_file_event or (lambda **k: {
            "accepted": True, "matched": 1, "marked_dirty": True, "paths": [k["path"]]}),
        list_dirty_files=list_dirty or (lambda **k: [{"project": "menhir", "path": "src/foo.py",
                                                      "dirty_at": "t", "operation": "edit"}]),
        stale_anchored_memories=stale or (lambda **k: [{"memory_uuid": "m1", "path": "src/foo.py"}]),
        **({"tool_event_dirty_stats": dirty_stats} if dirty_stats is not None else {}),
    )
    built = SimpleNamespace(graph_adapter=adapter)
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = SimpleNamespace(built=built)
    return TestClient(app)


@pytest.mark.unit
def test_dirty_endpoint_uses_complete_stats_separately_from_limited_lists():
    c = _client(
        list_dirty=lambda **_: [{"path": "one.py"}],
        stale=lambda **_: [{"memory_uuid": "m1", "path": "one.py"}],
        dirty_stats=lambda **_: {"dirty_files": 1200, "stale_anchors": 1300},
    )

    response = c.get("/api/tool-events/dirty")

    assert response.status_code == 200
    assert response.json()["counts"] == {"dirty_files": 1200, "stale_anchors": 1300}


@pytest.mark.unit
def test_endpoint_accepts_minimal_file_changed_event():
    c = _client()
    r = c.post("/api/tool-events", json={"event_type": "file_changed", "path": "src/foo.py"})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] is True and body["marked_dirty"] is True and body["matched"] == 1


@pytest.mark.unit
def test_endpoint_optional_metadata_is_non_fatal():
    seen = {}

    def _rec(**k):
        seen.update(k)
        return {"accepted": True, "matched": 0, "marked_dirty": False, "paths": [k["path"]]}

    c = _client(record_file_event=_rec)
    # only path + event_type; every other field omitted -> still 200.
    r = c.post("/api/tool-events", json={"event_type": "file_changed", "path": "src/new.py",
                                         "project_root": "/home/u/menhir"})
    assert r.status_code == 200
    assert seen["project"] == "menhir"  # derived from project_root basename
    assert seen["after_hash"] is None and seen["mtime"] is None


@pytest.mark.unit
def test_endpoint_unknown_event_type_is_accepted_and_ignored():
    c = _client()
    r = c.post("/api/tool-events", json={"event_type": "tool_ran", "path": "x"})
    assert r.status_code == 200 and r.json()["marked_dirty"] is False
    assert r.json()["ignored_reason"] == "unsupported event_type in v0"


@pytest.mark.unit
def test_endpoint_unknown_event_type_no_path_accepted():
    c = _client()
    r = c.post("/api/tool-events", json={"event_type": "tool_ran"})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] is True and body["marked_dirty"] is False
    assert body["ignored_reason"] == "unsupported event_type in v0"


@pytest.mark.unit
def test_endpoint_file_changed_no_path_400():
    c = _client()
    r = c.post("/api/tool-events", json={"event_type": "file_changed"})
    assert r.status_code == 400


@pytest.mark.unit
def test_endpoint_file_changed_blank_path_400():
    c = _client()
    r = c.post("/api/tool-events", json={"event_type": "file_changed", "path": "  "})
    assert r.status_code == 400


@pytest.mark.unit
def test_endpoint_sends_no_content_field():
    # a client that accidentally includes content: the server model drops it (not in ToolEventRequest).
    seen = {}

    def _rec(**k):
        seen.update(k)
        return {"accepted": True, "matched": 1, "marked_dirty": True, "paths": [k["path"]]}

    c = _client(record_file_event=_rec)
    c.post("/api/tool-events", json={"event_type": "file_changed", "path": "src/foo.py",
                                     "content": "SECRET FILE BODY"})
    assert "content" not in seen and "SECRET FILE BODY" not in json.dumps(seen)


@pytest.mark.unit
def test_dirty_diagnostic_endpoint():
    c = _client()
    r = c.get("/api/tool-events/dirty")
    assert r.status_code == 200
    body = r.json()
    assert body["counts"]["dirty_files"] == 1 and body["counts"]["stale_anchors"] == 1


@pytest.mark.unit
def test_dirty_diagnostic_returns_503_when_adapter_lacks_stale_method():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api.routes import router

    called = False

    def _list_dirty(**_k):
        nonlocal called
        called = True
        return []

    partial_adapter = SimpleNamespace(list_dirty_files=_list_dirty)
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = SimpleNamespace(built=SimpleNamespace(graph_adapter=partial_adapter))

    r = TestClient(app).get("/api/tool-events/dirty")
    assert r.status_code == 503
    assert r.json()["detail"] == "tool-event diagnostics unavailable"
    assert called is False


# ----------------------------------------------------------------------------- end-to-end smoke


class StatefulFakeGraph:
    """A tiny stateful graph that models the dirty/stale SEMANTICS (not raw Cypher) so the real
    ToolEventRepository can be exercised end to end: a file node + a memory anchored to it at a fixed
    time. record_file_event sets the file dirty (with a later dirty_at); stale detection then returns
    the pre-existing anchor because its file changed after it was anchored."""

    def __init__(self):
        # one memory anchored to src/foo.py on the 1st; the file has no dirty marker yet.
        self.anchors = [{"memory_uuid": "m1", "name": "foo behavior", "project": "menhir",
                         "path": "src/foo.py", "anchored_at": "2026-07-01T00:00:00Z"}]
        self.dirty: dict[str, dict] = {}  # path -> {dirty_at, op}

    def execute(self, query, params=None):
        params = params or {}
        if "SET f.structure_dirty = true" in query:
            matched = 0
            for p in params.get("paths", []):
                if any(a["path"] == p for a in self.anchors):  # file exists in the graph
                    self.dirty[p] = {"dirty_at": "2026-07-08T12:00:00Z", "op": params.get("op")}
                    matched += 1
            return [{"matched": matched}]
        if "f.dirty_at > a.created_at" in query:  # stale detection
            out = []
            for a in self.anchors:
                d = self.dirty.get(a["path"])
                if d and d["dirty_at"] > a["anchored_at"]:
                    out.append({"memory_uuid": a["memory_uuid"], "name": a["name"],
                                "project": a["project"], "path": a["path"],
                                "dirty_at": d["dirty_at"], "anchored_at": a["anchored_at"],
                                "operation": d["op"]})
            return out
        return []


@pytest.mark.unit
def test_smoke_file_change_makes_prior_anchor_stale():
    """SMOKE: an anchored memory + a later file_changed event -> the anchor is detectable as stale.
    Uses a stateful mock adapter, no live :8090 / Neo4j."""
    repo = ToolEventRepository(StatefulFakeGraph())
    # before the change: nothing is stale.
    assert repo.stale_anchored_memories(project="menhir") == []
    # a file edit event arrives for the anchored file.
    out = repo.record_file_event(path="src/foo.py", operation="edit", project="menhir",
                                 after_hash="newhash", source_client="claude_code")
    assert out["marked_dirty"] is True
    # now the pre-existing anchor (anchored 2026-07-01) is stale (file changed 2026-07-08).
    stale = repo.stale_anchored_memories(project="menhir")
    assert len(stale) == 1 and stale[0]["memory_uuid"] == "m1" and stale[0]["operation"] == "edit"


# ----------------------------------------------------------------------------- #964 project fallback


def _seq_fake(*responses):
    calls = iter(responses)
    fake = FakeNeo4j()
    fake.execute = lambda query, params=None: (fake.executed.append((query, params or {})),
                                               next(calls))[1]
    return fake


@pytest.mark.unit
def test_known_project_scoped_miss_never_falls_back():
    fake = _seq_fake([{"matched": 0}], [{"known": True, "matched": 0}])
    out = ToolEventRepository(fake).record_file_event(
        path="README.md", operation="edit", project="menhir")
    assert out["matched"] == 0 and out["marked_dirty"] is False
    assert out["project_fallback_used"] is False


@pytest.mark.unit
def test_unknown_project_ambiguous_fallback_marks_nothing():
    fake = _seq_fake([{"matched": 0}], [{"known": False, "matched": 0}])
    out = ToolEventRepository(fake).record_file_event(
        path="README.md", operation="edit", project="third")
    assert out["matched"] == 0 and out["marked_dirty"] is False
    assert out["project_fallback_used"] is True


@pytest.mark.unit
def test_unknown_project_single_project_fallback_marks():
    fake = _seq_fake([{"matched": 0}], [{"known": False, "matched": 1, "matched_project": "p1"}])
    out = ToolEventRepository(fake).record_file_event(
        path="src/x.py", operation="edit", project="alias")
    assert out["matched"] == 1 and out["marked_dirty"] is True
    assert out["project_fallback_used"] is True
    assert out["matched_project"] == "p1"
    assert set(out) == {
        "accepted", "matched", "marked_dirty", "paths", "project_fallback_used", "matched_project",
    }


@pytest.mark.unit
def test_fallback_is_one_separate_guarded_statement():
    fake = _seq_fake([{"matched": 0}], [{"known": False, "matched": 0}])
    ToolEventRepository(fake).record_file_event(
        path="a.py", old_path="b.py", operation="rename", project="alias")
    assert len(fake.executed) == 2
    scoped, fallback = fake.executed[0][0], fake.executed[1][0]
    assert "f.structure_project = $project" in scoped
    assert "MATCH (k:Entity {structure_project: $project}) WHERE k.structure_path IS NOT NULL" in fallback
    assert "count(DISTINCT coalesce(f.structure_project, ''))" in fallback
    assert fake.executed[1][1]["paths"] == ["a.py", "b.py"]


@pytest.mark.unit
def test_no_project_stays_path_only_single_query():
    fake = _seq_fake([{"matched": 0}])
    out = ToolEventRepository(fake).record_file_event(path="README.md", operation="edit")
    assert len(fake.executed) == 1
    assert out["project_fallback_used"] is False


def _file(repo_neo4j, project, path):
    repo_neo4j.execute(
        "CREATE (:Entity {structure_role: 'file', structure_project: $p, structure_path: $path})",
        params={"p": project, "path": path},
    )


def _dirty_set(repo_neo4j):
    rows = repo_neo4j.execute(
        "MATCH (f:Entity {structure_role: 'file'}) WHERE f.structure_dirty = true "
        "RETURN f.structure_project AS p, f.structure_path AS path"
    )
    return {(r["p"], r["path"]) for r in rows}


@pytest.mark.online
def test_online_unknown_project_does_not_mark_shared_readme(test_neo4j_repo):
    _file(test_neo4j_repo, "p1", "README.md")
    _file(test_neo4j_repo, "p2", "README.md")
    out = ToolEventRepository(test_neo4j_repo).record_file_event(
        path="README.md", operation="edit", project="third")
    assert out["matched"] == 0 and out["project_fallback_used"] is True
    assert _dirty_set(test_neo4j_repo) == set()


@pytest.mark.online
def test_online_known_project_missing_file_does_not_mark_other_project(test_neo4j_repo):
    _file(test_neo4j_repo, "p1", "src/a.py")
    _file(test_neo4j_repo, "p2", "src/only_p2.py")
    out = ToolEventRepository(test_neo4j_repo).record_file_event(
        path="src/only_p2.py", operation="edit", project="p1")
    assert out["matched"] == 0 and out["project_fallback_used"] is False
    assert _dirty_set(test_neo4j_repo) == set()


@pytest.mark.online
def test_online_unknown_project_distinctive_path_in_one_project_marks(test_neo4j_repo):
    _file(test_neo4j_repo, "p1", "src/distinct.py")
    _file(test_neo4j_repo, "p2", "README.md")
    out = ToolEventRepository(test_neo4j_repo).record_file_event(
        path="src/distinct.py", operation="edit", project="alias")
    assert out["matched"] == 1 and out["project_fallback_used"] is True
    assert _dirty_set(test_neo4j_repo) == {("p1", "src/distinct.py")}


@pytest.mark.online
def test_online_rename_across_projects_marks_nothing(test_neo4j_repo):
    _file(test_neo4j_repo, "p1", "src/old.py")
    _file(test_neo4j_repo, "p2", "src/new.py")
    out = ToolEventRepository(test_neo4j_repo).record_file_event(
        path="src/new.py", old_path="src/old.py", operation="rename", project="alias")
    assert out["matched"] == 0 and out["project_fallback_used"] is True
    assert _dirty_set(test_neo4j_repo) == set()


# ----------------------------------------------------------------------------- #1490 / #1491


@pytest.mark.unit
def test_endpoint_exposes_project_fallback_used():
    c = _client(record_file_event=lambda **k: {
        "accepted": True,
        "matched": 1,
        "marked_dirty": True,
        "paths": [k["path"]],
        "project_fallback_used": True,
        "matched_project": "menhir",
    })
    r = c.post("/api/tool-events", json={
        "event_type": "file_changed",
        "path": "src/distinct.py",
        "project": "unknown-alias",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["marked_dirty"] is True
    assert body["project_fallback_used"] is True
    assert body["matched_project"] == "menhir"

    c_direct = _client(record_file_event=lambda **k: {
        "accepted": True,
        "matched": 1,
        "marked_dirty": True,
        "paths": [k["path"]],
        "project_fallback_used": False,
        "matched_project": "menhir",
    })
    r_direct = c_direct.post("/api/tool-events", json={
        "event_type": "file_changed",
        "path": "src/foo.py",
        "project": "menhir",
    })
    assert r_direct.status_code == 200
    assert r_direct.json()["project_fallback_used"] is False
    assert r_direct.json()["matched_project"] == "menhir"


@pytest.mark.unit
def test_endpoint_blank_project_derives_from_project_root():
    seen = {}

    def _rec(**k):
        seen.update(k)
        return {"accepted": True, "matched": 1, "marked_dirty": True, "paths": [k["path"]]}

    c = _client(record_file_event=_rec)
    r = c.post("/api/tool-events", json={
        "event_type": "file_changed",
        "path": "src/foo.py",
        "project": "   ",
        "project_root": "/home/u/menhir",
    })
    assert r.status_code == 200
    assert seen["project"] == "menhir"


@pytest.mark.unit
def test_unscoped_project_none_uses_single_project_guard_neo4j():
    fake = _seq_fake([{"matched": 0}])
    out = ToolEventRepository(fake).record_file_event(path="README.md", operation="edit")
    assert out["matched"] == 0 and out["marked_dirty"] is False
    assert len(fake.executed) == 1
    query = fake.executed[0][0]
    assert "count(DISTINCT coalesce(f.structure_project, '')) AS nproj" in query
    assert "CASE WHEN nproj = 1 THEN files ELSE [] END" in query


@pytest.mark.unit
def test_unscoped_project_none_atomic_single_project_guard_falkor():
    from menhir.infrastructure.falkor_backend.queries import (
        mark_structure_files_dirty_falkor_detail,
    )

    fake_ambiguous = _seq_fake([])
    matched, matched_project = mark_structure_files_dirty_falkor_detail(
        fake_ambiguous, ["README.md"], None, "edit", None, None, "claude_code"
    )
    assert matched == 0 and matched_project is None
    assert len(fake_ambiguous.executed) == 1
    query = fake_ambiguous.executed[0][0]
    assert "count(DISTINCT coalesce(f.structure_project, '')) AS nproj" in query
    assert "WHERE nproj = 1" in query
    assert "UNWIND files AS f" in query

    fake_unique = _seq_fake([{"matched": 1, "matched_project": "p1"}])
    matched_unique, proj_unique = mark_structure_files_dirty_falkor_detail(
        fake_unique, ["src/only_p1.py"], None, "edit", None, None, "claude_code"
    )
    assert matched_unique == 1 and proj_unique == "p1"
    assert len(fake_unique.executed) == 1


@pytest.mark.unit
def test_falkor_unknown_project_eligibility_and_mark_are_one_command():
    from menhir.infrastructure.falkor_backend.queries import (
        mark_structure_files_dirty_unknown_project_falkor_detail,
    )

    for response, expected in [
        ({"known": True, "matched": 0}, (True, 0, None)),
        ({"known": False, "matched": 0}, (False, 0, None)),
        ({"known": False, "matched": 1, "matched_project": "p1"}, (False, 1, "p1")),
    ]:
        fake = _seq_fake([response])
        result = mark_structure_files_dirty_unknown_project_falkor_detail(
            fake, ["src/foo.py"], "alias", "edit", None, None, "claude_code"
        )
        assert result == expected
        assert len(fake.executed) == 1
        query, params = fake.executed[0]
        assert "WITH count(k) > 0 AS known" in query
        assert "NOT known AND nproj = 1 AS can_mark" in query
        assert "FOREACH (f IN CASE WHEN can_mark THEN files ELSE [] END" in query
        assert params["project"] == "alias"
        assert params["paths"] == ["src/foo.py"]


@pytest.mark.online
def test_online_no_project_does_not_mark_ambiguous_path_across_projects(test_neo4j_repo):
    _file(test_neo4j_repo, "p1", "README.md")
    _file(test_neo4j_repo, "p2", "README.md")
    out = ToolEventRepository(test_neo4j_repo).record_file_event(
        path="README.md", operation="edit"
    )
    assert out["matched"] == 0 and out["marked_dirty"] is False
    assert _dirty_set(test_neo4j_repo) == set()


@pytest.mark.unit
def test_hook_post_event_logs_missed_mark_and_stays_quiet_when_marked(
    tmp_path, monkeypatch, capsys
):
    import urllib.request

    log_path = tmp_path / "hook.log"
    monkeypatch.setenv("MENHIR_TURN_HOOK_LOG", str(log_path))
    hook = _load_hook()

    class _FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

    # 1. Successfully marked event stays completely quiet (no log, no stdout/stderr).
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=3.0: _FakeResp({
            "accepted": True,
            "matched": 1,
            "marked_dirty": True,
            "project_fallback_used": False,
        }),
    )
    assert hook.post_event({
        "path": "src/indexed.py",
        "operation": "edit",
        "source_client": "claude_code",
        "project_root": "/repo/menhir",
    }) is True
    assert not log_path.exists()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""

    # 2. Accepted-but-unmarked event logs an actionable missed-mark record while failing open.
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=3.0: _FakeResp({
            "accepted": True,
            "matched": 0,
            "marked_dirty": False,
            "project_fallback_used": True,
        }),
    )
    assert hook.post_event({
        "path": "src/unindexed.py",
        "operation": "write",
        "source_client": "claude_code",
        "project_root": "/repo/menhir",
    }) is True
    entry = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert entry == {
        "event": "tool_event_missed_mark",
        "source_client": "claude_code",
        "operation": "write",
        "path": "src/unindexed.py",
        "project": "menhir",
        "matched": 0,
        "marked_dirty": False,
        "project_fallback_used": True,
    }
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""

    # 3. Filename-only MENHIR_TURN_HOOK_LOG (no directory component) still writes cleanly.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MENHIR_TURN_HOOK_LOG", "missed-only.log")
    assert hook.post_event({
        "path": "src/no_dir_log.py",
        "operation": "edit",
        "source_client": "claude_code",
    }) is True
    bare_entry = json.loads((tmp_path / "missed-only.log").read_text(encoding="utf-8").strip())
    assert bare_entry["event"] == "tool_event_missed_mark"
    assert bare_entry["path"] == "src/no_dir_log.py"
