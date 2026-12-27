"""Graph-side tests for the evidence dump: determinism, fail-closed gates.

These run without a Beacon interpreter: the evidence document is Menhir's
own assertion about its index, and the fail-closed rules (intact index,
matching root, complete coverage, non-empty description) are enforced here
before any Beacon contact.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.services.beacon_evidence import (
    BeaconEvidenceError,
    capture_evidence,
    dump_evidence,
    require_evidence_guard,
    write_evidence_document,
)


_CURRENT_FINGERPRINT = object()


def _reader(
    *,
    root: str | None,
    coverage: dict | None = None,
    fingerprint: str | None | object = _CURRENT_FINGERPRINT,
    overview: dict | None = None,
    documents: list[dict] | None = None,
    files: list[dict] | None = None,
) -> SimpleNamespace:
    if fingerprint is _CURRENT_FINGERPRINT:
        fingerprint = (
            ProjectScanner().scan(root).scan_fingerprint
            if root is not None and Path(root).is_dir()
            else "unavailable-current-fingerprint"
        )
    resolved_coverage = coverage or {"known": True, "partial_index": False}
    guard_state = {
        "project_known": root is not None,
        "root_path": root or "",
        "scan_fingerprint": fingerprint,
        "files_discovered": 3,
        "files_eligible": 3,
        "files_indexed": 3 if resolved_coverage.get("known") else None,
        "partial_index": bool(resolved_coverage.get("partial_index")),
        "project_id": "project-id-1",
        "identity_known": True,
        "active_writers": (),
        "writer_revision": "writer-1",
    }
    return SimpleNamespace(
        _guard_state=guard_state,
        get_beacon_evidence_guard=lambda p, root_path=None: dict(guard_state),
        query_evidence_overview=lambda pid: (
            overview
            or {
                "description": "Fixture project for the evidence dump.",
                "indexed_description": "Fixture project for the evidence dump.",
                "stack": "python",
                "entities": {"file": 3},
                "edges": {"IMPORTS": 2},
                "coverage": {"known": True},
                "contains_repos": [],
            }
        ),
        query_evidence_documents=lambda pid: (
            documents
            or [
                {
                    "path": "README.md",
                    "name": "Read Me",
                    "doc_type": "generic",
                },
                {
                    "path": "docs/architecture.md",
                    "name": "Architecture",
                    "doc_type": "generic",
                },
            ]
        ),
        query_evidence_files=lambda pid: (
            files
            or [
                {"path": "src/core.py", "role": "file", "description": "core"},
                {"path": "src/__main__.py", "role": "entrypoint", "description": ""},
            ]
        ),
    )


def test_dump_shape_and_determinism(tmp_path: Path) -> None:
    reader = _reader(root=str(tmp_path))
    first = dump_evidence(reader, "fixture", tmp_path)
    second = dump_evidence(_reader(root=str(tmp_path)), "fixture", tmp_path)
    assert first == second
    assert first["evidence_version"] == "1.0"
    assert first["project"] == {
        "name": "fixture",
        "description": "Fixture project for the evidence dump.",
        "primary_language": "python",
        "root": str(tmp_path),
        "status": "experimental",
        "scan_fingerprint": ProjectScanner().scan(tmp_path).scan_fingerprint,
    }
    assert first["documents"][0]["path"] == "README.md"  # priority ordering
    assert [f["path"] for f in first["files"]] == [
        "src/__main__.py",
        "src/core.py",
    ]  # entrypoints first
    assert first["structure"] == {"entities": {"file": 3}, "edges": {"IMPORTS": 2}}


def test_document_type_uses_structure_reader_shape(tmp_path: Path) -> None:
    evidence = dump_evidence(
        _reader(
            root=str(tmp_path),
            documents=[
                {
                    "path": "docs/reference.md",
                    "name": "Reference",
                    "doc_type": "reference_article",
                }
            ],
        ),
        "fixture",
        tmp_path,
    )
    assert evidence["documents"] == [
        {
            "path": "docs/reference.md",
            "title": "Reference",
            "document_type": "reference_article",
        }
    ]


@pytest.mark.parametrize("unset", [None, "None", "", "  "])
def test_unset_document_type_becomes_documented_default(tmp_path: Path, unset) -> None:
    """PR #125 F1: an unset type (or its stringified "None") must never reach Beacon as a role."""
    row = {"path": ".agent/architecture.md", "name": "architecture.md", "doc_type": unset}
    evidence = dump_evidence(
        _reader(root=str(tmp_path), documents=[row]), "fixture", tmp_path
    )
    assert evidence["documents"] == [
        {
            "path": ".agent/architecture.md",
            "title": "architecture.md",
            "document_type": "generic",
        }
    ]


def test_written_document_is_deterministic_json(tmp_path: Path) -> None:
    reader = _reader(root=str(tmp_path))
    document = dump_evidence(reader, "fixture", tmp_path)
    path_a = write_evidence_document(document, tmp_path)
    path_b = write_evidence_document(document, tmp_path)
    try:
        assert path_a.read_bytes() == path_b.read_bytes()
        assert json.loads(path_a.read_text(encoding="utf-8")) == document
    finally:
        path_a.unlink(missing_ok=True)
        path_b.unlink(missing_ok=True)


def test_unindexed_project_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(BeaconEvidenceError, match="not indexed"):
        dump_evidence(_reader(root=None), "fixture", tmp_path)


def test_remote_project_is_refused_without_touching_disk(tmp_path: Path, monkeypatch) -> None:
    """A remote checkout's root text may exist on the server; it must never be scanned or git-read."""
    import menhir.services.beacon_evidence as evidence

    reader = _reader(root=str(tmp_path), fingerprint="fp")
    reader._guard_state["remote"] = True

    def _boom(*args, **kwargs):
        raise AssertionError("disk was touched for a remote project")

    monkeypatch.setattr(evidence, "read_git_state", _boom)
    monkeypatch.setattr(evidence, "ProjectScanner", _boom)
    with pytest.raises(BeaconEvidenceError, match="remote project"):
        dump_evidence(reader, "fixture", tmp_path)


def test_root_mismatch_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(BeaconEvidenceError, match="does not match"):
        dump_evidence(_reader(root="C:/somewhere/else"), "fixture", tmp_path)


def test_partial_index_fails_closed(tmp_path: Path) -> None:
    partial = _reader(
        root=str(tmp_path), coverage={"known": True, "partial_index": True}
    )
    with pytest.raises(BeaconEvidenceError, match="partial"):
        dump_evidence(partial, "fixture", tmp_path)


def test_missing_fingerprint_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(BeaconEvidenceError, match="fingerprint"):
        dump_evidence(
            _reader(root=str(tmp_path), fingerprint=None), "fixture", tmp_path
        )


def test_stale_fingerprint_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(BeaconEvidenceError, match="stale"):
        dump_evidence(
            _reader(root=str(tmp_path), fingerprint="stale-fingerprint"),
            "fixture",
            tmp_path,
        )


def test_active_structure_writer_fails_closed(tmp_path: Path) -> None:
    reader = _reader(root=str(tmp_path))
    reader._guard_state["active_writers"] = ("writer-2",)
    with pytest.raises(BeaconEvidenceError, match="being updated"):
        dump_evidence(reader, "fixture", tmp_path)


def test_missing_structure_identity_fails_closed(tmp_path: Path) -> None:
    reader = _reader(root=str(tmp_path))
    reader._guard_state["identity_known"] = False
    with pytest.raises(BeaconEvidenceError, match="no fenced structure identity"):
        dump_evidence(reader, "fixture", tmp_path)


def test_writer_revision_change_during_graph_reads_fails_closed(tmp_path: Path) -> None:
    reader = _reader(root=str(tmp_path))
    query_documents = reader.query_evidence_documents

    def interleaved_documents(*args, **kwargs):
        reader._guard_state["writer_revision"] = "writer-2"
        return query_documents(*args, **kwargs)

    reader.query_evidence_documents = interleaved_documents
    with pytest.raises(BeaconEvidenceError, match="changed while evidence was read"):
        dump_evidence(reader, "fixture", tmp_path)


def test_missing_description_fails_closed(tmp_path: Path) -> None:
    empty = _reader(
        root=str(tmp_path),
        overview={"description": "", "indexed_description": "", "stack": ""},
    )
    with pytest.raises(BeaconEvidenceError, match="refusing to invent"):
        dump_evidence(empty, "fixture", tmp_path)


def test_placeholder_description_is_never_published(tmp_path: Path) -> None:
    """PR #125 F4: a repo with neither .agent/README.md nor CLAUDE.md is indexed with the
    display placeholder "<stack> project"; the evidence must refuse rather than present it
    as the project's purpose."""
    synthesized = _reader(
        root=str(tmp_path),
        overview={"description": "python project", "indexed_description": "", "stack": "python"},
    )
    with pytest.raises(BeaconEvidenceError, match="refusing to invent"):
        dump_evidence(synthesized, "fixture", tmp_path)


def test_project_indexed_before_descriptions_were_recorded_fails_closed(tmp_path: Path) -> None:
    legacy = _reader(
        root=str(tmp_path),
        overview={"description": "python project", "indexed_description": None, "stack": "python"},
    )
    with pytest.raises(BeaconEvidenceError, match="re-ingest first"):
        dump_evidence(legacy, "fixture", tmp_path)


# ---------------------------------------------------------------------------
# Git state (PR #125 F2). Beacon's git tier cites HEAD and origin in the manifest, and the scan
# fingerprint excludes .git, so the guard must carry git state itself.
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    """Run git in a disposable fixture repository with a fixed, hook-free identity."""
    completed = subprocess.run(  # nosec B603 B607 - fixed argv, local fixture only
        [
            "git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=", *args,
        ],
        cwd=str(repo),
        capture_output=True,
        check=True,
    )
    return completed.stdout.decode("utf-8").strip()


def git_repo(repo: Path) -> Path:
    """Turn *repo* into a real git repository with one commit of its current tree."""
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "fixture: initial")
    return repo


def test_git_state_mirrors_beacon_availability(tmp_path: Path) -> None:
    from menhir.services.beacon_evidence import RepositoryGitState, read_git_state

    plain = tmp_path / "plain"
    plain.mkdir()
    assert read_git_state(plain) == RepositoryGitState(is_repository=False)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# r\n", encoding="utf-8")
    git_repo(repo)
    state = read_git_state(repo)
    assert state.is_repository is True
    assert state.head == git(repo, "rev-parse", "HEAD")
    assert state.origin_digest == ""

    git(repo, "remote", "add", "origin", "https://user:s3cr3t@example.invalid/o/r.git")
    with_origin = read_git_state(repo)
    assert with_origin.origin_digest and "s3cr3t" not in repr(with_origin)


def test_head_move_after_capture_is_not_current(tmp_path: Path) -> None:
    """An empty commit leaves the scan fingerprint unchanged but moves the manifest's HEAD."""
    (tmp_path / "README.md").write_text("# fixture\n", encoding="utf-8")
    git_repo(tmp_path)
    reader = _reader(root=str(tmp_path))
    _, guard = capture_evidence(reader, "fixture", tmp_path)
    fingerprint = ProjectScanner().scan(tmp_path).scan_fingerprint

    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "empty")

    assert ProjectScanner().scan(tmp_path).scan_fingerprint == fingerprint
    with pytest.raises(BeaconEvidenceError, match="git state"):
        require_evidence_guard(reader, "fixture", tmp_path, guard)


def test_origin_change_after_capture_is_not_current(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# fixture\n", encoding="utf-8")
    git_repo(tmp_path)
    reader = _reader(root=str(tmp_path))
    _, guard = capture_evidence(reader, "fixture", tmp_path)

    git(tmp_path, "remote", "add", "origin", "https://example.invalid/o/r.git")

    with pytest.raises(BeaconEvidenceError, match="git state"):
        require_evidence_guard(reader, "fixture", tmp_path, guard)


def test_becoming_a_git_repository_after_capture_is_not_current(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# fixture\n", encoding="utf-8")
    reader = _reader(root=str(tmp_path))
    _, guard = capture_evidence(reader, "fixture", tmp_path)

    git_repo(tmp_path)

    with pytest.raises(BeaconEvidenceError, match="git state"):
        require_evidence_guard(reader, "fixture", tmp_path, guard)


def test_unchanged_git_state_stays_current(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# fixture\n", encoding="utf-8")
    git_repo(tmp_path)
    reader = _reader(root=str(tmp_path))
    _, guard = capture_evidence(reader, "fixture", tmp_path)
    require_evidence_guard(reader, "fixture", tmp_path, guard)


def test_write_evidence_document_removes_scratch_file_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    class FailingHandle:
        def __init__(self, fd: int) -> None:
            self._fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            os.close(self._fd)

        def write(self, data: str) -> int:
            raise OSError("disk full")

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: FailingHandle(fd))
    with pytest.raises(OSError, match="disk full"):
        write_evidence_document({"a": 1}, tmp_path)
    assert not list(tmp_path.glob(".beacon-evidence-*.json"))
