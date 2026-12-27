"""The one file-selection ruleset shared by local ingest and the client observation scan.

Part of menhir.infrastructure.project_scanner. Two modes decide the candidate set:

* Git mode: the root sits inside a Git work tree that does not ignore it. The candidates are the
  index's regular files plus the untracked files Git does not ignore (``ls-files --cached
  --others --exclude-standard``), so Git's own ignore handling (nested ``.gitignore`` files, the
  parent's rules, ``info/exclude``, the global excludes file) decides, not a re-implementation.
* Walk mode: not in a work tree, or ignored by it. The walk applies the root's own ``.gitignore``.

Both modes then apply the same per-entry rules: symlinks and junctions, unrepresentable names,
case-collision groups, secret-named files, receipts and the per-file size limit. The walk itself
(skip directories, nested-repo boundaries) stays in ``ProjectScanner``.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from menhir.infrastructure.git_binding import run_git, run_git_strict
from menhir.infrastructure.project_scanner_core import _MAX_FILE_BYTES, _is_dir_link
from menhir.snapshot.policy import Decision, SelectionPolicy
from menhir.snapshot.protocol import BundlePathError, collision_key, normalize_bundle_path

_LOG = logging.getLogger(__name__)
_UNREADABLE_INDEX ="Could not read a UTF-8 Git index for this checkout"
_REGULAR_MODES = frozenset({"100644", "100755"})
_UNOPENED_DIRECTORY = re.compile(
    r"^warning: could not open directory '(.*)': [^'\r\n]*\r?$", re.MULTILINE
)


class ScanSelectionRefused(ValueError):
    """The scan cannot establish which files belong to the project, so it must not guess."""


@dataclass(frozen=True)
class GitCandidates:
    """Files Git considers part of the checkout, relative to the scan root with ``/``."""

    files: frozenset[str]
    directories: frozenset[str]
    #: Index entries that are not regular files (120000 symlink, 160000 gitlink).
    non_regular: int
    #: Directories Git could not open. It lists nothing below them and still exits 0.
    unreadable: frozenset[str] = frozenset()
    #: Members of ``directories`` that are there only so the walk reaches an unreadable one.
    unreadable_route: frozenset[str] = frozenset()

    @property
    def total(self) -> int:
        return len(self.files) + self.non_regular


def _git_answer(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    done = run_git(root, *args)
    if done is None or done.returncode != 0:
        raise ScanSelectionRefused(_UNREADABLE_INDEX)
    return done


def _entries(done: subprocess.CompletedProcess[bytes]) -> list[str]:
    try:
        text = done.stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ScanSelectionRefused(_UNREADABLE_INDEX) from error
    return [entry for entry in text.split("\0") if entry]


def _git_output(root: Path, *args: str) -> list[str]:
    return _entries(_git_answer(root, *args))


def _unopened_directories(root: Path, stderr: bytes) -> set[str]:
    """Directories Git warned it could not open, relative to *root*.

    Only the walk knows which of these it would enter, so it decides which ones refuse. A name
    it never meets (a dangling junction, a directory below a skipped one) must not.
    """
    named = _UNOPENED_DIRECTORY.findall(stderr.decode("utf-8", "surrogateescape"))
    if not named:
        return set()
    # Git names them from the top of the work tree, which may be above the scan root.
    shown = _git_answer(root, "rev-parse", "--show-prefix").stdout
    prefix = shown.decode("utf-8", "surrogateescape").rstrip("\r\n")
    found: set[str] = set()
    for name in named:
        if not name.startswith(prefix):
            raise ScanSelectionRefused(f"Git could not open the directory {name!r}")
        found.add(name.removeprefix(prefix).rstrip("/"))
    return found


def _index_entries(root: Path) -> tuple[set[str], set[str], int]:
    """Regular index files, gitlink paths, and the count of non-regular entries."""
    files: set[str] = set()
    gitlinks: set[str] = set()
    non_regular = 0
    for entry in _git_output(root, "ls-files", "--stage", "-z", "--", "."):
        metadata, _, path = entry.partition("\t")
        mode, _, stage = metadata.split()
        if stage != "0":
            raise ScanSelectionRefused("Resolve Git merge conflicts before scanning")
        # Index symlinks and gitlinks stay omitted even when checked out as plain files.
        if mode in _REGULAR_MODES:
            files.add(path)
            continue
        non_regular += 1
        if mode == "160000":
            gitlinks.add(path)
    return files, gitlinks, non_regular


def _untracked(root: Path) -> tuple[set[str], set[str], set[str]]:
    """Untracked, non-ignored files, untracked nested repositories (listed as ``dir/``), and the
    directories Git could not open."""
    files: set[str] = set()
    repos: set[str] = set()
    listing = _git_answer(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    for path in _entries(listing):
        if path.endswith("/"):
            repos.add(path.rstrip("/"))
        else:
            files.add(path)
    return files, repos, _unopened_directories(root, listing.stderr)


def _ignored_repos(root: Path) -> set[str]:
    """Gitignored nested repositories: an umbrella ignores its repos, and they stay boundaries."""
    listed = _git_output(
        root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
        "--", ".",
    )
    return {
        path.rstrip("/") for path in listed
        if path.endswith("/") and os.path.exists(root / path / ".git")
    }


def _ancestors(names: set[str]) -> set[str]:
    return {parent.as_posix() for name in names for parent in Path(name).parents} - {"."}


def read_git_candidates(root: Path) -> GitCandidates | None:
    """The Git candidate set, or ``None`` for walk mode. Refuses when Git cannot answer."""
    if not any(os.path.lexists(parent / ".git") for parent in (root, *root.parents)):
        return None
    try:
        ignored = run_git_strict(root, "check-ignore", "-q", "--", ".")
    except subprocess.TimeoutExpired as error:
        raise ScanSelectionRefused(_UNREADABLE_INDEX) from error
    except FileNotFoundError:
        # No git executable (the slim production image): scan as a plain directory, as before.
        _LOG.warning("git is not available; scanning %s as a plain directory", root)
        return None
    if ignored.returncode not in (0, 1):
        raise ScanSelectionRefused(_UNREADABLE_INDEX)
    if ignored.returncode == 0:
        return None  # the work tree ignores this directory: scan it as a plain directory
    files, gitlinks, non_regular = _index_entries(root)
    untracked, repos, unreadable = _untracked(root)
    files |= untracked
    # The walk must reach every boundary to record it, so the ancestors of nested repositories
    # and submodules stay traversable even when they hold no candidate file themselves. It must also
    # reach every directory Git could not open, to refuse the ones it would have scanned.
    directories = _ancestors(files | gitlinks | repos | _ignored_repos(root))
    route = (_ancestors(unreadable) | unreadable) - directories
    return GitCandidates(
        frozenset(files), frozenset(directories | route), non_regular,
        unreadable=frozenset(unreadable), unreadable_route=frozenset(route),
    )


class SelectionRules:
    """Per-entry rules for one scan; counts the files it omits."""

    def __init__(self, root: Path, git: GitCandidates | None) -> None:
        self.root = root
        self.git = git
        self.policy = SelectionPolicy(max_file_bytes=_MAX_FILE_BYTES)
        self.omitted = 0
        self._listings: dict[Path, dict[str, int]] = {}

    def _collides(self, path: Path, rel: str) -> bool:
        # Two names that map to one collision key cannot both be represented. Omitting every
        # member of the group keeps the result independent of directory enumeration order.
        parent = path.parent
        groups = self._listings.get(parent)
        if groups is None:
            groups = self._listings[parent] = {}
            prefix = "" if parent == self.root else parent.relative_to(self.root).as_posix() + "/"
            for name in os.listdir(parent):
                sibling = prefix + name
                # An unreadable directory refuses the scan. Counting it here would omit it and its
                # readable sibling instead, without a word.
                if (
                    self.git is None
                    or sibling in self.git.files
                    or sibling in self.git.directories - self.git.unreadable_route
                ):
                    key = collision_key(sibling)
                    groups[key] = groups.get(key, 0) + 1
        return groups.get(collision_key(rel), 0) > 1

    def directory_selected(self, full: str, rel: str) -> bool:
        """The file-name secret check does not apply to directories, but the secret-directory rule
        does: `<dir>/.` under `.ssh`, `.aws` and the like is refused, so that subtree is skipped.

        Junctions, unrepresentable names, collisions and receipts skip the subtree; a skipped
        directory is not a skipped file.
        """
        if _is_dir_link(full) or ":" in rel:
            return False
        try:
            normalize_bundle_path(rel)
        except BundlePathError:
            return False
        if self._collides(Path(full), rel):
            return False
        return self.policy.classify(rel + "/.", 0).decision is Decision.INCLUDE

    def file_selected(self, full: str, rel: str) -> bool:
        """True when the file belongs to the project; otherwise it is counted as omitted."""
        if self._file_ok(full, rel):
            return True
        self.omitted += 1
        return False

    def _file_ok(self, full: str, rel: str) -> bool:
        if os.path.islink(full) or _is_dir_link(full):
            return False
        try:
            normalized = normalize_bundle_path(rel)
        except BundlePathError:
            return False
        if ":" in rel or self._collides(Path(full), rel):
            return False
        # OMIT, and REFUSE for secret-named files: the file never leaves the machine and the
        # scan still succeeds.
        verdict = self.policy.classify(normalized, os.path.getsize(full))
        return verdict.decision is Decision.INCLUDE

    def omitted_files(self, selected: int) -> int:
        """Files the project holds that the scan does not index, counted the same on both paths.

        Git mode counts every index entry and untracked candidate that was not selected,
        including ones under skipped directories, without enumerating those directories.
        Walk mode counts the files the walk reached (after ``.gitignore``) and rejected.
        """
        if self.git is None:
            return self.omitted
        return self.git.total - selected
