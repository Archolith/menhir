"""Offline observation selection must precede every source and manifest read."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from menhir.infrastructure import project_scanner_core
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.snapshot import observation_scan
from menhir.snapshot.observation_scan import ObservationScanError, scan_observation


def test_filesystem_selection_guards_fixed_reads_and_nested_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".gitignore").write_text("ignored.py\nrequirements.txt\n")
    (tmp_path / "ignored.py").write_text("def ignored(): pass")
    (tmp_path / "requirements.txt").write_text("excluded-dependency")
    (tmp_path / "main.py").write_text("import ignored\ndef visible(): pass")
    (tmp_path / ".menhir").mkdir()
    (tmp_path / ".menhir/private.py").write_text("def private(): pass")
    (tmp_path / "child/.git").mkdir(parents=True)
    (tmp_path / "child/nested.py").write_text("def nested(): pass")
    reads: set[str] = set()
    real_read = project_scanner_core.read_text_utf8

    def record(path: str | Path) -> str:
        reads.add(Path(path).name)
        return real_read(path)

    monkeypatch.setattr(project_scanner_core, "read_text_utf8", record)
    result = scan_observation(tmp_path)
    assert "main.py" in reads
    assert reads <= {"main.py", ".gitignore"}
    assert not result.dependencies and not result.imports
    assert [symbol.name for symbol in result.symbols] == ["visible"]
    assert [nested.name for nested in result.nested_repos] == ["child"]
    assert result.omitted_files == 1
    assert not any(d.rel_path == ".menhir" for d in result.directories)


def test_refusal_precedes_parsing_and_does_not_change_local_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "main.py").write_text("def visible(): pass")
    (tmp_path / ".env.py").write_text("def forbidden(): pass")
    with monkeypatch.context() as scoped:
        scoped.setattr(project_scanner_core, "read_text_utf8", lambda _: pytest.fail("parsed before refusal"))
        with pytest.raises(ObservationScanError, match="dotenv"):
            scan_observation(tmp_path)
    assert "visible" in {s.name for s in ProjectScanner().scan(tmp_path).symbols}


def test_oversized_manifest_cannot_supply_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observation_scan, "_MAX_FILE_BYTES", 12)
    (tmp_path / "requirements.txt").write_text("excluded-dependency")
    result = scan_observation(tmp_path)
    assert not result.dependencies and not result.files
    assert result.omitted_files == 1


def test_missing_required_parser_refuses_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "main.ts").write_text("export function f() {}")
    monkeypatch.setattr(observation_scan, "_get_parser", lambda language: None)
    with pytest.raises(ObservationScanError, match="typescript"):
        scan_observation(tmp_path)


def test_git_keeps_dirty_tracked_content_without_untracked_metadata(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    (tmp_path / "main.py").write_text("def original(): pass")
    git("add", "main.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "fixture")
    (tmp_path / "main.py").write_text("def dirty(): pass")
    (tmp_path / ".env").write_text("excluded")
    (tmp_path / "requirements.txt").write_text("untracked-dependency")
    (tmp_path / "private").mkdir()
    (tmp_path / "private/local.py").write_text("def untracked(): pass")
    result = scan_observation(tmp_path)
    assert result.indexed_dirty and result.indexed_commit
    assert [s.name for s in result.symbols] == ["dirty"]
    assert not result.directories and not result.dependencies
    git("add", ".env")
    with pytest.raises(ObservationScanError, match="dotenv"):
        scan_observation(tmp_path)


def test_failed_index_is_not_a_filesystem_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(observation_scan, "_git", lambda *args: None)
    with pytest.raises(ObservationScanError, match="Git index"):
        scan_observation(tmp_path)
