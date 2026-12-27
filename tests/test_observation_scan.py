"""Offline observation selection must precede every source and manifest read."""

from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from menhir.infrastructure import project_scanner_core, project_scanner_selection
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.snapshot import observation, observation_scan
from menhir.snapshot.observation_scan import ObservationScanError, encode_project, scan_observation
from menhir.snapshot.protocol import PROVISIONAL_LIMITS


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
    # `.menhir` is an omitted directory, not an omitted file: only files are counted.
    assert result.omitted_files == 0
    assert not any(d.rel_path == ".menhir" for d in result.directories)


def test_secret_named_file_is_omitted_before_parsing_and_scan_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "main.py").write_text("def visible(): pass")
    (tmp_path / ".env.py").write_text("def forbidden(): pass")
    reads: set[str] = set()
    real_read = project_scanner_core.read_text_utf8

    def record(path: str | Path) -> str:
        reads.add(Path(path).name)
        return real_read(path)

    monkeypatch.setattr(project_scanner_core, "read_text_utf8", record)
    result = scan_observation(tmp_path)
    assert ".env.py" not in reads
    assert [f.rel_path for f in result.files] == ["main.py"]
    assert [s.name for s in result.symbols] == ["visible"]
    assert result.omitted_files == 1
    monkeypatch.undo()
    assert "visible" in {s.name for s in ProjectScanner().scan(tmp_path).symbols}


def test_secret_like_directory_name_is_not_refused(tmp_path: Path) -> None:
    (tmp_path / ".env").mkdir()
    (tmp_path / ".env/pyvenv.cfg").write_text("home = x")
    (tmp_path / "main.py").write_text("def visible(): pass")
    result = scan_observation(tmp_path)
    assert ".env" in {d.rel_path for d in result.directories}
    assert result.omitted_files == 0
    # The whole observation must also encode and decode: the server applies the same rule.
    from menhir.snapshot.observation import decode_observation, encode_observation

    decode_observation(encode_observation(result))


def test_unrepresentable_and_colliding_names_are_omitted_not_fatal(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("def visible(): pass")
    (tmp_path / "Readme.md").write_text("a")
    (tmp_path / "README.md").write_text("b")
    expected = 2
    if os.name != "nt":
        (tmp_path / "aux.c").write_text("int x;")  # reserved device name on Windows
        expected += 1
    if len({p.name for p in tmp_path.iterdir()}) < 3:
        pytest.skip("case-insensitive filesystem cannot hold a case collision")
    result = scan_observation(tmp_path)
    assert [f.rel_path for f in result.files] == ["main.py"]
    # Every member of a collision group is omitted, independent of enumeration order.
    assert result.omitted_files == expected
    from menhir.snapshot.observation import decode_observation, encode_observation

    decode_observation(encode_observation(result))


@pytest.mark.skipif(os.name == "nt", reason="NTFS treats a colon as an alternate data stream")
def test_colon_in_name_is_omitted(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("def visible(): pass")
    try:
        (tmp_path / "t:1.md").write_text("x")
    except OSError:
        pytest.skip("filesystem forbids ':' in names")
    result = scan_observation(tmp_path)
    assert [f.rel_path for f in result.files] == ["main.py"]
    assert result.omitted_files == 1


def test_oversized_manifest_cannot_supply_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(project_scanner_selection, "_MAX_FILE_BYTES", 12)
    (tmp_path / "requirements.txt").write_text("excluded-dependency")
    result = scan_observation(tmp_path)
    assert not result.dependencies and not result.files
    assert result.omitted_files == 1


def test_missing_required_parser_refuses_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "main.ts").write_text("export function f() {}")
    monkeypatch.setattr(observation_scan, "_get_parser", lambda language: None)
    with pytest.raises(ObservationScanError, match="typescript"):
        scan_observation(tmp_path)


def test_git_keeps_dirty_tracked_and_untracked_files_but_not_secrets(tmp_path: Path) -> None:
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
    assert sorted(s.name for s in result.symbols) == ["dirty", "untracked"]
    # Untracked, non-ignored files are observed; the untracked secret is omitted and counted.
    assert {d.rel_path for d in result.directories} == {"private"}
    assert "untracked-dependency" in result.dependencies
    assert result.omitted_files == 1
    git("add", ".env")
    tracked_secret = scan_observation(tmp_path)
    assert sorted(f.rel_path for f in tracked_secret.files) == ["main.py", "private/local.py", "requirements.txt"]
    # A tracked secret is omitted and counted exactly once, like an untracked one.
    assert tracked_secret.omitted_files == 1


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=root, check=True, capture_output=True, text=True, input=stdin,
    )
    return done.stdout.strip()


def test_untracked_project_inside_parent_repo_is_scanned(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    project = tmp_path / "proj"
    project.mkdir()
    (project / "main.py").write_text("def visible(): pass")
    # Untracked, non-ignored files are part of the project: no refusal, tracked or not.
    assert [f.rel_path for f in scan_observation(project).files] == ["main.py"]
    _git(tmp_path, "add", "proj/main.py")
    assert [f.rel_path for f in scan_observation(project).files] == ["main.py"]


def test_empty_git_checkout_without_files_does_not_refuse(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    assert scan_observation(tmp_path).files == []


def test_unmerged_index_refuses(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-b", "main")
    (tmp_path / "a.py").write_text("def a(): pass\n")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-m", "base")
    _git(tmp_path, "checkout", "-b", "other")
    (tmp_path / "a.py").write_text("def other(): pass\n")
    _git(tmp_path, "commit", "-am", "other")
    _git(tmp_path, "checkout", "main")
    (tmp_path / "a.py").write_text("def mine(): pass\n")
    _git(tmp_path, "commit", "-am", "mine")
    merge = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "merge", "other"],
        cwd=tmp_path, capture_output=True,
    )
    assert merge.returncode != 0
    # The merge must have stopped on a conflict, not on a missing identity (CI has none).
    assert _git(tmp_path, "ls-files", "-u")
    with pytest.raises(ObservationScanError, match="merge conflicts"):
        scan_observation(tmp_path)


def test_index_symlink_and_gitlink_entries_are_omitted_even_as_plain_files(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "main.py").write_text("def visible(): pass\n")
    (tmp_path / "link.py").write_text("def hidden(): pass\n")  # plain file on disk
    _git(tmp_path, "add", "main.py")
    blob = _git(tmp_path, "hash-object", "-w", "--stdin", stdin="main.py")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.py")
    sub = tmp_path / "sub"
    _git(tmp_path, "init", str(sub))
    (sub / "inner.py").write_text("def inner(): pass\n")
    _git(sub, "add", "inner.py")
    _git(sub, "commit", "-m", "inner")
    commit = _git(sub, "rev-parse", "HEAD")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{commit},sub")
    result = scan_observation(tmp_path)
    assert [f.rel_path for f in result.files] == ["main.py"]
    assert result.omitted_files == 2  # one 120000 entry, one 160000 entry
    assert [s.name for s in result.symbols] == ["visible"]


def test_nested_repo_is_recorded_identically_by_plain_and_observation_scans(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "main.py").write_text("def visible(): pass\n")
    _git(tmp_path, "add", "main.py")
    sub = tmp_path / "sub"
    _git(tmp_path, "init", str(sub))
    (sub / "inner.py").write_text("def inner(): pass\n")
    _git(sub, "add", "inner.py")
    _git(sub, "commit", "-m", "inner")
    commit = _git(sub, "rev-parse", "HEAD")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{commit},sub")
    plain = ProjectScanner().scan(tmp_path)
    observed = scan_observation(tmp_path)
    assert [n.rel_path for n in plain.nested_repos] == ["sub"]
    assert observed.nested_repos == plain.nested_repos


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_junction_directory_is_omitted_and_not_counted_as_a_file(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real/a.py").write_text("def a(): pass\n")
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "jn"), str(tmp_path / "real")],
        capture_output=True,
    )
    assert made.returncode == 0
    result = scan_observation(tmp_path)
    assert [f.rel_path for f in result.files] == ["real/a.py"]
    assert result.omitted_files == 0


def test_failed_index_is_not_a_filesystem_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(project_scanner_selection, "run_git", lambda *args: None)
    with pytest.raises(ObservationScanError, match="Git index"):
        scan_observation(tmp_path)


def _dense_project(root: Path) -> None:
    # Few files: a scan makes many file system calls, and a thread left busy by an earlier test in
    # the same worker makes each one about 50 times slower. 40 files took over 60 s in CI.
    for index in range(4):
        body = "\n\n".join(f"def handler_{index}_{n}(value): return value" for n in range(20))
        (root / f"mod_{index:02d}.py").write_text(body)
        (root / f"test_mod_{index:02d}.py").write_text(f"import mod_{index:02d}\n{body}")


def test_an_oversized_project_is_sent_with_fewer_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1487: the caps do not bound the bytes, and a refusal would index nothing."""
    _dense_project(tmp_path)
    full = len(encode_project(tmp_path))
    monkeypatch.setattr(observation, "MAX_OBSERVATION_BYTES", full * 3 // 4)

    payload = encode_project(tmp_path)

    assert len(payload) <= full * 3 // 4
    scan = observation.observation_to_scan(
        observation.decode_observation(payload), name="n", root_path="r"
    )
    # Every file and test link is kept. Tests lose their symbols first.
    assert not scan.partial_index and scan.files_indexed == 8
    assert len(scan.test_edges) == 4
    assert scan.symbols and scan.truncated_symbol_files
    assert all(path.startswith("test_") for path in scan.truncated_symbol_files)


def test_data_files_do_not_count_towards_the_source_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are listed but never parsed or sent, and the higher file cap now keeps more of them."""
    (tmp_path / "main.py").write_text("def f(): pass\n")
    (tmp_path / "tests" / "fixtures" / "api").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures" / "api" / "big.json").write_text("[" + "1," * 500 + "1]")
    monkeypatch.setattr(observation_scan, "PROVISIONAL_LIMITS", replace(PROVISIONAL_LIMITS, max_total_bytes=100))
    assert scan_observation(tmp_path).files_indexed == 2
    (tmp_path / "main.py").write_text("x = 1\n" * 50)
    with pytest.raises(ObservationScanError, match="limits"):
        scan_observation(tmp_path)


def test_a_project_that_cannot_fit_is_refused_by_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dense_project(tmp_path)
    monkeypatch.setattr(observation, "MAX_OBSERVATION_BYTES", 200)
    with pytest.raises(observation.ObservationTooLarge, match="too_large"):
        encode_project(tmp_path)


def test_a_client_scan_keeps_the_limits_that_fit_an_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A local scan may be larger, because it is saved folder by folder and never sent."""
    for name in "abc":
        (tmp_path / f"{name}.py").write_text("def one(): pass\ndef two(): pass\n")
    monkeypatch.setattr(observation_scan, "REMOTE_MAX_KEY_FILES", 2)
    monkeypatch.setattr(observation_scan, "REMOTE_MAX_SYMBOLS", 2)

    sent, local = scan_observation(tmp_path), ProjectScanner().scan(tmp_path)

    assert (len(sent.files), len(sent.symbols), sent.partial_index) == (2, 2, True)
    assert sent.capped_files == ["c.py"]
    assert (len(local.files), len(local.symbols), local.capped_files) == (3, 6, [])
    assert sent.scan_fingerprint == local.scan_fingerprint
