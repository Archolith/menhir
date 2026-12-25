"""Parity between ProjectScanner and scan_observation under the shared selection ruleset.

The scanner and the observation entry point must select exactly the same files.  Each fixture
builds both results and compares normalised dataclasses.asdict output, then asserts
fixture-specific selection so both paths cannot be equally wrong.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_core import ProjectScanResult
from menhir.infrastructure.project_scanner_selection import ScanSelectionRefused
from menhir.snapshot.observation_scan import ObservationScanError, scan_observation


def _normalised(scan: ProjectScanResult) -> dict[str, Any]:
    """Field dict with every list sorted by repr, like tests/test_observation_roundtrip.py."""
    out = dataclasses.asdict(scan)
    for key, value in out.items():
        if isinstance(value, list):
            out[key] = sorted(value, key=repr)
    return out


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=root, check=True, capture_output=True, text=True, input=stdin,
    )
    return done.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _make_file_symlink(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link)
        return True
    except OSError:
        return False


def _make_dir_link(link: Path, target: Path) -> bool:
    if os.name == "nt":
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        return done.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


def _assert_scan(
    root: Path,
    expected_files: list[str],
    expected_omitted: int,
    expected_nested: list[str],
    expected_dirs: list[str] | None = None,
) -> tuple[ProjectScanResult, ProjectScanResult]:
    scanner = ProjectScanner().scan(root)
    observed = scan_observation(root)
    assert _normalised(scanner) == _normalised(observed)
    for result in (scanner, observed):
        assert sorted(f.rel_path for f in result.files) == expected_files
        assert result.omitted_files == expected_omitted
        assert [n.rel_path for n in result.nested_repos] == expected_nested
        if expected_dirs is not None:
            assert sorted(d.rel_path for d in result.directories) == expected_dirs
    return scanner, observed


def test_git_repo_selection_parity(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, "tracked.py", "def original(): pass\n")
    _git(tmp_path, "add", "tracked.py")
    _git(tmp_path, "commit", "-m", "base")
    _write(tmp_path, "tracked.py", "def dirty(): pass\n")  # dirty tracked file
    _write(tmp_path, ".gitignore", "ignored.py\n")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-m", "gitignore")
    _write(tmp_path, "ignored.py", "ignored\n")  # ignored by .gitignore
    _write(tmp_path, "untracked.py", "def untracked(): pass\n")
    _write(tmp_path, "config/.env", "secret\n")  # secret-named file
    _write(tmp_path, "id_rsa", "secret\n")  # secret-named file
    _write(tmp_path, ".env/normal.py", "def normal(): pass\n")  # secret-named dir is not omitted
    link_made = _make_file_symlink(tmp_path / "link.py", tmp_path / "tracked.py")
    link_target = tmp_path / "linktarget"
    link_target.mkdir()
    _write(link_target, "inside.py", "def inside(): pass\n")
    dir_link_made = _make_dir_link(tmp_path / "linkdir", link_target)

    sub = tmp_path / "sub"
    sub.mkdir()
    _git(sub, "init")
    _write(sub, "inner.py", "def inner(): pass\n")
    _git(sub, "add", "inner.py")
    _git(sub, "commit", "-m", "inner")
    sub_commit = _git(sub, "rev-parse", "HEAD")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{sub_commit},sub")

    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init")
    _write(clone, "inner.py", "def inner_clone(): pass\n")
    _git(clone, "add", "inner.py")
    _git(clone, "commit", "-m", "clone")

    # Two secrets + gitlink; plus the file symlink, and the one entry Git lists for the directory
    # link (the link itself on POSIX, the file inside the junction on Windows), when created.
    expected_omitted = 3 + (1 if link_made else 0) + (1 if dir_link_made else 0)
    scanner, observed = _assert_scan(
        tmp_path,
        [".env/normal.py", ".gitignore", "linktarget/inside.py", "tracked.py", "untracked.py"],
        expected_omitted,
        ["clone", "sub"],
        [".env", "config", "linktarget"],  # config holds only an omitted secret; the directory stays
    )
    for result in (scanner, observed):
        rel_paths = {f.rel_path for f in result.files}
        assert "ignored.py" not in rel_paths
        assert "config/.env" not in rel_paths
        assert "id_rsa" not in rel_paths
        assert "link.py" not in rel_paths or not link_made
        assert "linkdir" not in rel_paths or not dir_link_made


def test_non_git_directory_with_gitignore(tmp_path: Path) -> None:
    _write(tmp_path, ".gitignore", "ignored.py\n")
    _write(tmp_path, "ignored.py", "ignored\n")
    _write(tmp_path, ".env", "secret\n")
    _write(tmp_path, "id_rsa", "secret\n")
    _write(tmp_path, "main.py", "def visible(): pass\n")
    _assert_scan(
        tmp_path,
        [".gitignore", "main.py"],
        2,
        [],
    )


def test_plain_directory_inside_ignored_parent_uses_own_gitignore(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, ".gitignore", "ignored_dir/\n")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-m", "parent")
    root = tmp_path / "ignored_dir"
    _write(root, ".gitignore", "secret.py\n")
    _write(root, "secret.py", "secret\n")
    _write(root, "main.py", "def visible(): pass\n")
    _assert_scan(
        root,
        [".gitignore", "main.py"],
        0,
        [],
    )


def test_subdirectory_of_repo_with_parent_ignored_file(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, ".gitignore", "sub/ignored.py\n")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-m", "parent")
    root = tmp_path / "sub"
    _write(root, "tracked.py", "def tracked(): pass\n")
    _git(tmp_path, "add", "sub/tracked.py")
    _git(tmp_path, "commit", "-m", "tracked")
    _write(root, "ignored.py", "ignored\n")
    _write(root, "present.py", "def present(): pass\n")
    _assert_scan(
        root,
        ["present.py", "tracked.py"],
        0,
        [],
    )


def test_linked_worktree_selection_parity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _write(repo, "tracked.py", "def tracked(): pass\n")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-m", "base")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "--detach", str(wt))
    _write(wt, "tracked.py", "def dirty(): pass\n")
    _write(wt, "untracked.py", "def untracked(): pass\n")
    _write(wt, ".env", "secret\n")
    _assert_scan(
        wt,
        ["tracked.py", "untracked.py"],
        1,
        [],
    )


def test_umbrella_records_nested_repos_below_an_intermediate_directory(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, "top.py", "def top(): pass\n")
    _write(tmp_path, ".gitignore", "projects/a/\n")  # an umbrella ignores its repositories
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "umbrella")
    for name in ("a", "b"):  # a is gitignored, b is untracked; neither has a sibling file
        repo = tmp_path / "projects" / name
        repo.mkdir(parents=True)
        _git(repo, "init")
        _write(repo, "inner.py", "def inner(): pass\n")
    _assert_scan(tmp_path, [".gitignore", "top.py"], 0, ["projects/a", "projects/b"])


def test_root_two_levels_below_an_ignored_directory_is_scanned_as_a_plain_directory(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, ".gitignore", "ignored/\n")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-m", "parent")
    root = tmp_path / "ignored" / "inner"
    _write(root, "main.py", "def visible(): pass\n")
    _write(root, ".env", "secret\n")
    _assert_scan(root, ["main.py"], 1, [])


def _go_module_seen_by_scan(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from menhir.infrastructure import polyglot_treesitter_imports as imports_module

    seen: list[str] = []
    real = imports_module._read_go_module_path

    def spy(path: Path) -> str:
        seen.append(real(path))
        return seen[-1]

    monkeypatch.setattr(imports_module, "_read_go_module_path", spy)
    ProjectScanner().scan(root)
    return seen[-1]


def test_go_mod_is_read_only_when_the_scan_selected_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "go.mod", "module example.com/app\n\ngo 1.21\n")
    _write(tmp_path, "main.go", 'package main\n\nimport "example.com/app/pkg"\n')
    _write(tmp_path, "pkg/run.go", "package pkg\n\nfunc Run() {}\n")
    assert _go_module_seen_by_scan(tmp_path, monkeypatch) == "example.com/app"
    # An ignored go.mod is not selected, so the scan must not read its module path (F-8).
    _write(tmp_path, ".gitignore", "go.mod\n")
    assert _go_module_seen_by_scan(tmp_path, monkeypatch) == ""


def test_empty_git_directory_refuses(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(ScanSelectionRefused):
        ProjectScanner().scan(tmp_path)
    with pytest.raises(ObservationScanError, match="Git index"):
        scan_observation(tmp_path)


def _differing_repo(root: Path) -> None:
    """A repo where git mode and walk mode select different files."""
    _git(root, "init")
    _write(root, ".gitignore", "tracked_ignored.py\nignored.py\n")
    _write(root, "a.py", "def a(): pass\n")
    _write(root, "tracked_ignored.py", "def forced(): pass\n")
    _git(root, "add", ".gitignore", "a.py")
    _git(root, "add", "-f", "tracked_ignored.py")
    _git(root, "commit", "-m", "base")
    _write(root, "ignored.py", "ignored\n")
    _write(root, "untracked.py", "def untracked(): pass\n")


def _break_git(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    real_run = subprocess.run

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if argv and argv[0] == "git":
            raise error
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


def test_git_mode_selection_differs_from_walk_mode(tmp_path: Path) -> None:
    _differing_repo(tmp_path)
    files = sorted(f.rel_path for f in ProjectScanner().scan(tmp_path).files)
    assert files == [".gitignore", "a.py", "tracked_ignored.py", "untracked.py"]


def test_missing_git_executable_falls_back_to_the_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _differing_repo(tmp_path)
    _break_git(monkeypatch, FileNotFoundError("git"))
    with caplog.at_level("WARNING"):
        scanner = ProjectScanner().scan(tmp_path)
        observed = scan_observation(tmp_path)
    # Walk mode: the root .gitignore applies even to the tracked file, .git is skipped.
    for result in (scanner, observed):
        assert sorted(f.rel_path for f in result.files) == [".gitignore", "a.py", "untracked.py"]
    assert _normalised(scanner) == _normalised(observed)
    warnings = [r for r in caplog.records if str(tmp_path) in r.getMessage()]
    assert warnings and all(r.levelname == "WARNING" for r in warnings)


def test_git_timeout_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _differing_repo(tmp_path)
    _break_git(monkeypatch, subprocess.TimeoutExpired("git", 30))
    with pytest.raises(ScanSelectionRefused):
        ProjectScanner().scan(tmp_path)
    with pytest.raises(ObservationScanError, match="Git index"):
        scan_observation(tmp_path)


@contextmanager
def _denied(*directories: Path) -> Iterator[None]:
    """Make the operating system refuse to list each directory, then restore it."""
    if os.name == "nt":
        who = subprocess.run(
            [os.path.join(os.environ["SYSTEMROOT"], "System32", "whoami.exe"),
             "/user", "/fo", "csv", "/nh"],
            check=True, capture_output=True, text=True,
        ).stdout
        sid = who.strip().rsplit(",", 1)[1].strip('"')

    def change(directory: Path, *, deny: bool) -> None:
        if os.name == "nt":
            action = ["/deny", f"*{sid}:(RD)"] if deny else ["/remove:d", f"*{sid}"]
            subprocess.run(["icacls", str(directory), *action], check=True, capture_output=True)
        else:
            directory.chmod(0 if deny else 0o755)

    changed: list[Path] = []
    try:
        for directory in directories:
            change(directory, deny=True)
            changed.append(directory)
        try:
            for directory in directories:
                os.listdir(directory)
        except PermissionError:
            pass
        else:
            pytest.skip("this account can list any directory (root)")
        yield
    finally:
        for directory in changed:
            change(directory, deny=False)


@pytest.mark.parametrize("root_rel", [".", "sub"])
@pytest.mark.parametrize("denied", ["src/protected", "only/deep"])
def test_an_unreadable_untracked_directory_refuses(
    tmp_path: Path, denied: str, root_rel: str
) -> None:
    """Git only warns about it, so a silent scan would prune every file indexed from it."""
    _git(tmp_path, "init")
    root = tmp_path / root_rel
    _write(root, "src/keep.py", "def keep(): pass\n")
    _write(root, f"{denied}/a.py", "def a(): pass\n")
    with _denied(root / denied):
        with pytest.raises(OSError, match="could not traverse"):
            ProjectScanner().scan(root)
        with pytest.raises(ObservationScanError, match="could not traverse"):
            scan_observation(root)
    assert f"{denied}/a.py" in {f.rel_path for f in ProjectScanner().scan(root).files}


def _git_cannot_open(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Add Git's warning for each name, for failures only Git has (Python can read the path)."""
    real_run = subprocess.run
    warnings = "".join(
        f"warning: could not open directory '{name}/': No such file or directory\n" for name in names
    ).encode()

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        done = real_run(argv, *args, **kwargs)
        if argv[0] == "git" and "--others" in argv and "--ignored" not in argv:
            done.stderr += warnings
        return done

    monkeypatch.setattr(subprocess, "run", run)


def test_a_directory_only_git_cannot_open_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, "src/deep/a.py", "def a(): pass\n")
    _git_cannot_open(monkeypatch, "src/deep")
    with pytest.raises(OSError, match="could not traverse"):
        ProjectScanner().scan(tmp_path)


def test_unopened_names_the_walk_never_enters_do_not_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dangling junction, a directory below a skipped one, and one removed during the scan."""
    _git(tmp_path, "init")
    _write(tmp_path, "a.py", "def a(): pass\n")
    (tmp_path / "node_modules" / "pkg" / "sub").mkdir(parents=True)
    _git_cannot_open(monkeypatch, "link", "node_modules/pkg/sub", "node_modules/pkg/lost", "gone/x")
    _assert_scan(tmp_path, ["a.py"], 0, [], [])


@pytest.mark.parametrize("unopened", ["Foo", "Foo/deep"])
def test_an_unreadable_case_twin_refuses_instead_of_hiding_its_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unopened: str
) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, "foo/a.py", "def a(): pass\n")
    if (tmp_path / "FOO").exists():
        pytest.skip("case-insensitive file system")
    (tmp_path / unopened).mkdir(parents=True)
    _git_cannot_open(monkeypatch, unopened)
    with pytest.raises(OSError, match="could not traverse"):
        ProjectScanner().scan(tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="only Windows limits path length to 260 characters")
def test_a_long_untracked_path_is_scanned(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    rel = "/".join(["src", "d" * 90, "e" * 90, "f" * 90, "a.py"])
    try:
        _write(tmp_path, rel, "def a(): pass\n")
    except OSError:
        pytest.skip("this Windows does not allow long paths")
    assert rel in {f.rel_path for f in ProjectScanner().scan(tmp_path).files}


def test_an_unreadable_directory_the_scan_skips_does_not_refuse(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _write(tmp_path, ".gitignore", "data/\n")
    _write(tmp_path, "a.py", "def a(): pass\n")
    _write(tmp_path, "data/b.py", "ignored\n")
    _write(tmp_path, "node_modules/c.js", "skipped by name\n")
    with _denied(tmp_path / "data", tmp_path / "node_modules"):
        _assert_scan(tmp_path, [".gitignore", "a.py"], 0, [], [])
