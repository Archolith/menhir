"""S3 audit C19 (S3.5.6 F01-F10): Beacon evidence keyed by identity, bound-only, git-honest.

Safety properties pinned here:

1. Evidence for project P holds only content indexed under P's ``project_id``; two checkouts with
   one display name never mix.
2. Evidence is served only for a bound identity (``coalesce(state, 'bound') = 'bound'``).
3. A git failure or timeout is never reported as an unborn HEAD or a fresh state.

Tier note: the graph-query tests below drive the REAL ``GraphStructureReads`` /
``StructureGraphWriter`` query code against a recording store (query shape, no live graph) and
against the live Neo4j test instance (skipped when none is running). No FalkorDB-lite harness is
installed in this environment; the Cypher is shared by both backends.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import menhir.services.beacon_evidence as module
from menhir.domain.repository_identity import remote_key
from menhir.infrastructure.graph_structure_reads import GraphStructureReads
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.mcp.contracts_tool import _attach_background_warnings
from menhir.services.beacon_evidence import (
    BeaconEvidenceError,
    GitStateError,
    build_provider_evidence,
    capture_evidence,
    read_git_state,
    require_evidence_guard,
)

COMMIT = "a" * 40


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _capture_reader(root: Path, **guard_overrides: Any) -> SimpleNamespace:
    fingerprint = ProjectScanner().scan(root).scan_fingerprint
    guard = {
        "project_known": True,
        "ambiguous": False,
        "identity_state": "bound",
        "root_path": str(root),
        "scan_fingerprint": fingerprint,
        "files_discovered": 1,
        "files_eligible": 1,
        "files_indexed": 1,
        "partial_index": False,
        "project_id": "pid-A",
        "identity_known": True,
        "active_writers": (),
        "writer_revision": "w-1",
    }
    guard.update(guard_overrides)
    calls: list[tuple[str, str]] = []
    documents = [
        {"path": "README.md", "name": "Read Me", "doc_type": None, "source": ""},
        {"path": "/home/other/notes.md", "name": "Notes", "source": "document-ingest"},
    ]

    def record(kind: str, value: Any):
        def read(project_id: str) -> Any:
            calls.append((kind, project_id))
            return value

        return read

    return SimpleNamespace(
        calls=calls,
        guard=guard,
        get_beacon_evidence_guard=lambda p, root_path=None: dict(guard),
        query_evidence_overview=record(
            "overview",
            {
                "indexed_description": "A fixture.",
                "stack": " python ",
                "entities": {"file": 1, "document": 1},
                "edges": {},
            },
        ),
        query_evidence_documents=record("documents", documents),
        query_evidence_files=record(
            "files", [{"path": "src/a.py", "role": "file", "description": ""}]
        ),
    )


def _fixture_repo(tmp_path: Path) -> Path:
    (tmp_path / "README.md").write_text("# fixture\n\nA fixture.\n", encoding="utf-8")
    return tmp_path


def _guard(**overrides: Any) -> dict[str, Any]:
    guard: dict[str, Any] = {
        "project_known": True,
        "ambiguous": False,
        "identity_state": "bound",
        "name": "shop",
        "root_path": "/srv/checkouts/shop",
        "scan_fingerprint": "fp-1",
        "files_discovered": 2,
        "files_eligible": 2,
        "files_indexed": 2,
        "partial_index": False,
        "indexed_commit": COMMIT,
        "indexed_repository": "https://git.example.com/org/shop.git",
        "indexed_dirty": False,
        "identity_known": True,
        "active_writers": (),
        "writer_revision": "w-1",
    }
    guard.update(overrides)
    return guard


class ProviderReader:
    def __init__(self, *guards: dict[str, Any], writers: list[dict[str, Any]] | None = None):
        self.guards = list(guards)
        self.reads: list[tuple[str, str]] = []
        if writers is not None:
            self.describe_active_writers = lambda project_id: writers

    def get_beacon_evidence_guard_by_id(self, project_id: str) -> dict[str, Any]:
        return self.guards.pop(0) if len(self.guards) > 1 else self.guards[0]

    def query_evidence_overview(self, project_id: str) -> dict[str, Any]:
        self.reads.append(("overview", project_id))
        return {
            "indexed_description": "A shop.",
            "stack": "python",
            "entities": {"file": 1},
            "edges": {},
        }

    def query_evidence_files(self, project_id: str) -> list[dict[str, Any]]:
        self.reads.append(("files", project_id))
        return []

    def query_evidence_documents(self, project_id: str) -> list[dict[str, Any]]:
        self.reads.append(("documents", project_id))
        return []


# ---------------------------------------------------------------------------
# F01: reads keyed by project_id; guard matches the exact identity
# ---------------------------------------------------------------------------


def test_capture_reads_content_by_the_guards_project_id(tmp_path: Path) -> None:
    repo = _fixture_repo(tmp_path)
    reader = _capture_reader(repo)

    capture_evidence(reader, "shop", repo)

    assert {pid for _, pid in reader.calls} == {"pid-A"}
    assert {kind for kind, _ in reader.calls} == {"overview", "documents", "files"}


def test_provider_reads_content_by_project_id_not_name() -> None:
    reader = ProviderReader(_guard())

    build_provider_evidence(reader, "pid-A")

    assert {pid for _, pid in reader.reads} == {"pid-A"}


def test_same_name_guard_without_a_root_is_ambiguous_and_refused(tmp_path: Path) -> None:
    repo = _fixture_repo(tmp_path)
    reader = _capture_reader(repo, ambiguous=True)
    with pytest.raises(BeaconEvidenceError, match="more than one indexed project"):
        capture_evidence(reader, "shop", repo)


def _guard_rows(*roots: str) -> list[dict[str, Any]]:
    return [
        {
            "root_path": root,
            "scan_fingerprint": f"fp-{i}",
            "files_indexed": 1,
            "partial_index": False,
            "project_id": f"pid-{i}",
            "identity_known": True,
            "active_writers": [],
            "writer_revision": "w",
            "bound_host": "",
            "identity_state": "bound",
        }
        for i, root in enumerate(roots)
    ]


def test_guard_picks_the_identity_whose_root_matches_exactly(tmp_path: Path) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    neo4j = MagicMock()
    neo4j.execute.return_value = _guard_rows(str(there), str(here))
    writer = StructureGraphWriter(neo4j=neo4j)

    guard = writer.get_beacon_evidence_guard("shop", root_path=str(here))

    assert guard["project_id"] == "pid-1"
    assert guard["ambiguous"] is False
    query = neo4j.execute.call_args.args[0]
    assert "LIMIT" not in query.upper()  # no prefilter limit: every same-named row is seen


def test_guard_sees_a_matching_row_past_the_fiftieth_same_named_project(
    tmp_path: Path,
) -> None:
    here = tmp_path / "here"
    roots = [str(tmp_path / f"elsewhere-{i}") for i in range(50)] + [str(here)]
    neo4j = MagicMock()
    neo4j.execute.return_value = _guard_rows(*roots)
    writer = StructureGraphWriter(neo4j=neo4j)

    guard = writer.get_beacon_evidence_guard("shop", root_path=str(here))

    assert guard["project_id"] == "pid-50"
    assert guard["ambiguous"] is False


def test_guard_sees_a_duplicate_past_the_fiftieth_same_named_project(tmp_path: Path) -> None:
    here = tmp_path / "here"
    roots = [str(tmp_path / f"elsewhere-{i}") for i in range(50)] + [str(here), str(here)]
    neo4j = MagicMock()
    neo4j.execute.return_value = _guard_rows(*roots)
    writer = StructureGraphWriter(neo4j=neo4j)

    guard = writer.get_beacon_evidence_guard("shop", root_path=str(here))

    assert guard == {"project_known": True, "ambiguous": True}


def test_guard_without_a_root_refuses_to_guess_between_same_named_projects() -> None:
    neo4j = MagicMock()
    neo4j.execute.return_value = _guard_rows("/a/shop", "/b/shop")
    guard = StructureGraphWriter(neo4j=neo4j).get_beacon_evidence_guard("shop")
    assert guard == {"project_known": True, "ambiguous": True}


def test_guard_with_a_root_matching_two_rows_is_still_ambiguous(tmp_path: Path) -> None:
    neo4j = MagicMock()
    neo4j.execute.return_value = _guard_rows(str(tmp_path), str(tmp_path))
    guard = StructureGraphWriter(neo4j=neo4j).get_beacon_evidence_guard(
        "shop", root_path=str(tmp_path)
    )
    assert guard["ambiguous"] is True


class RecordingStore:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows or []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return list(self.rows)


@pytest.mark.parametrize("method", ["query_evidence_overview", "query_evidence_files",
                                    "query_evidence_documents"])
def test_evidence_reads_filter_on_project_id_only(method: str) -> None:
    store = RecordingStore()
    getattr(GraphStructureReads(store), method)("pid-A")
    (query, params), = store.calls
    assert params == {"pid": "pid-A"}
    assert "structure_project_id: $pid" in query
    assert "structure_project:" not in query and "structure_project =" not in query


def test_overview_tally_excludes_document_ingest_nodes() -> None:
    store = RecordingStore()
    GraphStructureReads(store).query_evidence_overview("pid-A")
    query = store.calls[0][0]
    assert "document-ingest" in query  # excluded from the entity tally (F05)


# #910: a deleted file keeps its row (role 'removed_file') while a memory or todo links to it, so it
# must not be counted or matched as an indexed file. A row with NO structure_role still counts, so
# the test has to be `coalesce(...) <> ...`: a bare `<>` would drop the null rows.


def test_which_paths_indexed_leaves_out_retired_removed_file_rows() -> None:
    store = RecordingStore()
    assert GraphStructureReads(store).which_paths_indexed("shop", ["src/a.py"]) == set()
    (query, params), = store.calls
    assert "coalesce(n.structure_role, '') <> 'removed_file'" in query
    assert "n.structure_role <> " not in query
    assert params == {"proj": "shop", "paths": ["src/a.py"]}


def test_overview_tally_leaves_out_retired_removed_file_rows() -> None:
    store = RecordingStore()
    GraphStructureReads(store).query_overview("shop")
    query = store.calls[0][0]
    assert "coalesce(n.structure_role, '') <> 'removed_file'" in query
    assert "n.structure_role <> " not in query


def test_evidence_overview_tally_leaves_out_retired_removed_file_rows() -> None:
    store = RecordingStore()
    GraphStructureReads(store).query_evidence_overview("pid-A")
    query = store.calls[0][0]
    assert "coalesce(n.structure_role, '') <> 'removed_file'" in query
    assert "n.structure_role <> " not in query


# ---------------------------------------------------------------------------
# F02: bound-state rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["superseded", "conflicted", "retired"])
def test_provider_refuses_an_identity_that_is_not_bound(state: str) -> None:
    with pytest.raises(BeaconEvidenceError, match=f"{state}, not bound"):
        build_provider_evidence(ProviderReader(_guard(identity_state=state)), "pid-A")


@pytest.mark.parametrize("state", ["superseded", "conflicted"])
def test_capture_refuses_an_identity_that_is_not_bound(tmp_path: Path, state: str) -> None:
    repo = _fixture_repo(tmp_path)
    with pytest.raises(BeaconEvidenceError, match=f"{state}, not bound"):
        capture_evidence(_capture_reader(repo, identity_state=state), "shop", repo)


def test_repository_listing_and_by_id_guard_apply_the_bound_rule() -> None:
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    writer = StructureGraphWriter(neo4j=neo4j)
    writer.list_indexed_repositories()
    listing = neo4j.execute.call_args.args[0]
    assert "coalesce(p.state, 'bound') = 'bound'" in listing
    # A project with no identity is not listed: the identity is required, not optional.
    assert "OPTIONAL MATCH (p:ProjectIdentity" not in listing
    assert "p IS NULL" not in listing
    writer.get_beacon_evidence_guard_by_id("pid-A")
    assert "coalesce(p.state, 'bound') AS identity_state" in neo4j.execute.call_args.args[0]


# ---------------------------------------------------------------------------
# F04: buffered warnings keep a JSON result JSON
# ---------------------------------------------------------------------------


def test_warnings_join_a_json_object_under_background_errors() -> None:
    original = json.dumps({"b": 1, "a": "é"}, sort_keys=True, ensure_ascii=True)
    result = _attach_background_warnings(original, ["w1", "w2"])
    parsed = json.loads(result)
    assert parsed == {"a": "é", "b": 1, "background_errors": ["w1", "w2"]}
    assert "[background-error]" not in result
    assert result == json.dumps(parsed, sort_keys=True, ensure_ascii=True)  # same style


def test_warnings_keep_default_style_for_a_default_style_object() -> None:
    original = json.dumps({"z": 1, "a": 2})
    result = _attach_background_warnings(original, ["w"])
    assert list(json.loads(result)) == ["z", "a", "background_errors"]


def test_warnings_keep_key_order_and_unescaped_text() -> None:
    original = json.dumps({"z": "é", "a": 2}, ensure_ascii=False, indent=2)
    result = _attach_background_warnings(original, ["w"])
    assert list(json.loads(result)) == ["z", "a", "background_errors"]
    assert "é" in result


@pytest.mark.parametrize("text", ["[1, 2]", '{"broken": ', "plain text", ""])
def test_warnings_append_text_to_non_object_results(text: str) -> None:
    result = _attach_background_warnings(text, ["w1"])
    assert result == f"{text}\n\n[background-error] w1"


# ---------------------------------------------------------------------------
# F05: document-ingest nodes never reach evidence
# ---------------------------------------------------------------------------


def test_capture_excludes_document_ingest_documents(tmp_path: Path) -> None:
    repo = _fixture_repo(tmp_path)
    document, _ = capture_evidence(_capture_reader(repo), "shop", repo)
    assert [d["path"] for d in document["documents"]] == ["README.md"]


# ---------------------------------------------------------------------------
# F06 (partial): fence keys and named writers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key,value", [("name", "renamed"), ("root_path", "/moved")])
def test_provider_refuses_a_rename_or_move_during_the_read(key: str, value: str) -> None:
    with pytest.raises(BeaconEvidenceError, match="re-indexed while evidence was read"):
        build_provider_evidence(ProviderReader(_guard(), _guard(**{key: value})), "pid-A")


def test_active_writer_refusal_names_each_writer_and_age() -> None:
    reader = ProviderReader(
        _guard(active_writers=("w-live",)),
        writers=[{"identity": "pid-A", "id": "w-live", "age_s": 42, "label": "ingest"}],
    )
    with pytest.raises(BeaconEvidenceError) as raised:
        build_provider_evidence(reader, "pid-A")
    message = str(raised.value)
    assert "w-live (ingest) active for 42s" in message


def test_active_writer_refusal_falls_back_to_the_raw_registrations() -> None:
    with pytest.raises(BeaconEvidenceError, match=r"1 writer\(s\) \[w-raw\]"):
        build_provider_evidence(ProviderReader(_guard(active_writers=("w-raw",))), "pid-A")


# ---------------------------------------------------------------------------
# F07: hardened git, typed failures
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # nosec B603 B607 - fixed argv, local fixture
        ["git", "-c", "user.name=f", "-c", "user.email=f@example.invalid", *args],
        cwd=str(repo), capture_output=True, check=True,
    )


def test_unborn_head_is_a_real_empty_head(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    state = read_git_state(tmp_path)
    assert state.is_repository is True and state.head == ""


def test_git_timeout_is_not_an_unborn_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()

    def hang(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(module, "run_git_strict", hang)
    with pytest.raises(GitStateError, match="timed out"):
        read_git_state(tmp_path)


def test_git_launch_failure_is_not_an_unborn_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()

    def missing(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(module, "run_git_strict", missing)
    with pytest.raises(GitStateError, match="could not run"):
        read_git_state(tmp_path)


def test_a_corrupt_repository_is_a_failure_not_an_unborn_head(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()  # not a repository: rev-parse fails, HEAD names no branch
    with pytest.raises(GitStateError):
        read_git_state(tmp_path)


def test_git_failure_at_publication_check_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fixture_repo(tmp_path)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")
    reader = _capture_reader(repo)
    _, guard = capture_evidence(reader, "shop", repo)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(module, "run_git_strict", boom)
    with pytest.raises(BeaconEvidenceError):
        require_evidence_guard(reader, "shop", repo, guard)


def test_git_runs_with_the_hardened_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, ...]] = []
    real = subprocess.run

    def spy(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        seen.append(tuple(argv))
        return real(argv, *args, **kwargs)

    _git(tmp_path, "init", "-q")
    monkeypatch.setattr("menhir.infrastructure.git_binding.subprocess.run", spy)
    read_git_state(tmp_path)
    assert seen
    for argv in seen:
        assert "protocol.allow=never" in argv and "core.fsmonitor=false" in argv
        assert any(str(part).startswith("core.hooksPath=") for part in argv)


# ---------------------------------------------------------------------------
# F08: normalization, primary_language, empty repository
# ---------------------------------------------------------------------------


def test_leading_slash_scp_url_normalizes_like_the_plain_spelling() -> None:
    assert remote_key("git@github.com:/org/shop.git") == "github.com/org/shop"
    assert remote_key("git@github.com:/org/shop.git") == remote_key("git@github.com:org/shop.git")
    assert module.normalize_repository("git@github.com:/org/shop.git") == "github.com/org/shop"


def test_primary_language_uses_one_derivation_in_both_versions(tmp_path: Path) -> None:
    repo = _fixture_repo(tmp_path)
    v10, _ = capture_evidence(_capture_reader(repo), "shop", repo)
    v11 = build_provider_evidence(ProviderReader(_guard()), "pid-A")
    assert v10["project"]["primary_language"] == "python"  # stripped, as in 1.1
    assert v11["project"]["primary_language"] == "python"


@pytest.mark.parametrize("repository", ["", "   "])
def test_empty_indexed_repository_is_refused(repository: str) -> None:
    with pytest.raises(BeaconEvidenceError, match="no recorded repository origin"):
        build_provider_evidence(ProviderReader(_guard(indexed_repository=repository)), "pid-A")


# ---------------------------------------------------------------------------
# F09: one scan per call path; test-only helper is not public API
# ---------------------------------------------------------------------------


def test_each_evidence_path_scans_the_checkout_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fixture_repo(tmp_path)
    reader = _capture_reader(repo)
    real_scan = ProjectScanner.scan
    scans: list[Path] = []

    def counting(self: ProjectScanner, root: Any, name: Any = None, **more: Any) -> Any:
        scans.append(Path(root))
        return real_scan(self, root, name, **more)

    monkeypatch.setattr(ProjectScanner, "scan", counting)
    _, guard = capture_evidence(reader, "shop", repo)
    assert len(scans) == 1
    require_evidence_guard(reader, "shop", repo, guard)
    assert len(scans) == 2  # one per call path: the publication check is a later point in time


def test_dump_evidence_is_not_exported_but_still_importable() -> None:
    assert "dump_evidence" not in module.__all__
    assert callable(module.dump_evidence)


# ---------------------------------------------------------------------------
# F01/F02/F05 against the live test Neo4j (skipped when no instance is running)
# ---------------------------------------------------------------------------


@pytest.fixture
def two_same_named_projects(test_neo4j_repo):
    """Two identities, one display name; one superseded; one document-ingest node.

    Also an orphan project with the same origin and no identity: it must not be listed, so
    ``pid-A`` stays the only lookup for that origin.
    """
    test_neo4j_repo.execute(
        """
        CREATE (pa:ProjectIdentity {project_id: 'pid-A', state: 'bound', active_writers: []})
        CREATE (pb:ProjectIdentity {project_id: 'pid-B', state: 'superseded', active_writers: []})
        CREATE (a:Entity {structure_project: 'shop', structure_project_id: 'pid-A',
                          structure_role: 'project', structure_path: '', stack: 'python',
                          content: 'A', indexed_description: 'A shop', root_path: '/a/shop',
                          indexed_repository: 'https://git.example.com/org/shop.git'})
        CREATE (b:Entity {structure_project: 'shop', structure_project_id: 'pid-B',
                          structure_role: 'project', structure_path: '', stack: 'rust',
                          content: 'B', indexed_description: 'B shop', root_path: '/b/shop',
                          indexed_repository: 'https://git.example.com/org/shop.git'})
        CREATE (fa:Entity {structure_project: 'shop', structure_project_id: 'pid-A',
                           structure_role: 'file', structure_path: 'src/a.py', content: 'a'})
        CREATE (fb:Entity {structure_project: 'shop', structure_project_id: 'pid-B',
                           structure_role: 'file', structure_path: 'src/b.rs', content: 'b'})
        CREATE (da:Entity {structure_project: 'shop', structure_project_id: 'pid-A',
                           structure_role: 'document', structure_path: 'README.md',
                           name: 'README.md'})
        CREATE (di:Entity {structure_project: 'shop', structure_project_id: 'pid-A',
                           structure_role: 'document', structure_path: 'doc:notes',
                           name: 'notes', source: 'document-ingest'})
        CREATE (o:Entity {structure_project: 'orphan-shop', structure_project_id: 'pid-orphan',
                          structure_role: 'project', structure_path: '', stack: 'python',
                          content: 'O', indexed_description: 'Orphan shop', root_path: '/o/shop',
                          indexed_repository: 'https://git.example.com/org/shop.git'})
        CREATE (fa)-[:IMPORTS]->(fa)
        """
    )
    return StructureGraphWriter(test_neo4j_repo)


def test_live_same_name_projects_never_mix(two_same_named_projects) -> None:
    writer = two_same_named_projects
    assert [f["path"] for f in writer.query_evidence_files("pid-A")] == ["src/a.py"]
    assert [f["path"] for f in writer.query_evidence_files("pid-B")] == ["src/b.rs"]
    overview_a = writer.query_evidence_overview("pid-A")
    assert overview_a["stack"] == "python"
    assert overview_a["entities"].get("file") == 1


def test_live_document_ingest_is_not_counted_or_trusted(two_same_named_projects) -> None:
    writer = two_same_named_projects
    assert writer.query_evidence_overview("pid-A")["entities"]["document"] == 1
    sources = {d["path"]: d["source"] for d in writer.query_evidence_documents("pid-A")}
    assert sources == {"README.md": "", "doc:notes": "document-ingest"}


def test_live_superseded_identity_is_not_listed_and_guard_reports_state(
    two_same_named_projects,
) -> None:
    writer = two_same_named_projects
    assert [r["project_id"] for r in writer.list_indexed_repositories()] == ["pid-A"]
    assert writer.get_beacon_evidence_guard_by_id("pid-B")["identity_state"] == "superseded"
    assert writer.get_beacon_evidence_guard("shop", root_path="/b/shop")["project_id"] == "pid-B"
    assert writer.get_beacon_evidence_guard("shop")["ambiguous"] is True
