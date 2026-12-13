"""Offline observation scan. The caller must explicitly encode the observation."""

from __future__ import annotations

import os
from pathlib import Path

from menhir.infrastructure.git_binding import _git
from menhir.infrastructure.polyglot_treesitter import _get_parser, lang_for_path
from menhir.infrastructure.project_scanner import (
    _MAX_FILE_BYTES,
    ProjectScanner,
    ProjectScanResult,
    ScanReadError,
)
from menhir.snapshot.policy import Decision, SelectionPolicy
from menhir.infrastructure.project_scanner_core import _ALWAYS_SKIP_DIRS
from menhir.snapshot.protocol import (
    PROVISIONAL_LIMITS,
    BundlePathError,
    collision_key,
    normalize_bundle_path,
)


class ObservationScanError(ValueError):
    """Local scan refusal. This diagnostic belongs on the client only."""


def _tracked_paths(root: Path) -> tuple[set[str] | None, int]:
    """Apply the existing sync contract to Git checkouts, including dirty tracked files."""
    if not any(os.path.lexists(parent / ".git") for parent in (root, *root.parents)):
        return None, 0
    entries = _git(root, "ls-files", "--stage", "-z", "--", ".")
    if entries is None or "\ufffd" in entries:
        raise ObservationScanError("Could not read a UTF-8 Git index for this checkout")
    tracked: set[str] = set()
    omitted = 0
    for entry in entries.split("\0"):
        if not entry:
            continue
        metadata, _, path = entry.partition("\t")
        mode, _, stage = metadata.split()
        if stage != "0":
            raise ObservationScanError("Resolve Git merge conflicts before scanning")
        # Index symlinks and gitlinks must stay omitted even when checked out as plain files.
        if mode in {"100644", "100755"}:
            tracked.add(path)
        else:
            omitted += 1
    return tracked, omitted


def _has_disk_files(root: Path) -> bool:
    """True when the project directory holds any file the scanner could consider."""
    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _ALWAYS_SKIP_DIRS]
        if filenames:
            return True
    return False


def _checked_root(path: Path) -> Path:
    root = path.resolve(strict=True)
    if not root.is_dir():
        raise ObservationScanError("Expected a project directory")
    ignore = root / ".gitignore"
    if ignore.is_symlink() or (ignore.is_file() and ignore.stat().st_size > _MAX_FILE_BYTES):
        raise ObservationScanError("Cannot safely apply .gitignore")
    return root


class _Selector:
    """The scanner's ``select`` hook: decides what is observed and counts omitted files."""

    def __init__(self, root: Path, tracked: set[str] | None) -> None:
        self.root = root
        self.tracked = tracked
        self.policy = SelectionPolicy(
            max_file_bytes=min(PROVISIONAL_LIMITS.max_file_bytes, _MAX_FILE_BYTES)
        )
        self.omitted = 0
        self.count = 0
        self.total = 0
        self.directories = {
            parent.as_posix() for name in tracked or () for parent in Path(name).parents
        }
        self._listings: dict[Path, dict[str, int]] = {}

    def collides(self, file: Path, rel: str) -> bool:
        # Two names that map to one collision key cannot both be represented. Omitting every
        # member of the group keeps the result independent of directory enumeration order.
        parent = file.parent
        groups = self._listings.get(parent)
        if groups is None:
            groups = self._listings[parent] = {}
            prefix = "" if parent == self.root else parent.relative_to(self.root).as_posix() + "/"
            for name in os.listdir(parent):
                sibling = prefix + name
                if self.tracked is None or sibling in self.tracked or sibling in self.directories:
                    key = collision_key(sibling)
                    groups[key] = groups.get(key, 0) + 1
        return groups.get(collision_key(rel), 0) > 1

    def __call__(self, file: Path, size: int | None) -> bool:
        rel = file.relative_to(self.root).as_posix()
        if self.tracked is not None and rel not in (
            self.directories if size is None else self.tracked
        ):
            return False
        if size is None:
            return self._select_directory(file, rel)
        return self._select_file(file, rel, size)

    def _select_directory(self, file: Path, rel: str) -> bool:
        # Directories are never secrets: the file-name check does not apply to them.
        # Junctions, unrepresentable names and collisions skip the subtree, and a
        # skipped directory is not a skipped file.
        if file.is_symlink() or file.is_junction() or ":" in rel:
            return False
        try:
            normalize_bundle_path(rel)
        except BundlePathError:
            return False
        if self.collides(file, rel):
            return False
        verdict = self.policy.classify(rel + "/.", 0)
        return verdict.decision is Decision.INCLUDE

    def _select_file(self, file: Path, rel: str, size: int) -> bool:
        if file.is_symlink() or file.is_junction():
            self.omitted += 1
            return False
        try:
            normalized = normalize_bundle_path(rel)
        except BundlePathError:
            self.omitted += 1
            return False
        if ":" in rel or self.collides(file, rel):
            self.omitted += 1
            return False
        verdict = self.policy.classify(normalized, size)
        if verdict.decision is not Decision.INCLUDE:
            # OMIT, and REFUSE for secret-named files: the file never leaves the machine
            # and the scan still succeeds. Omissions are counted, not fatal.
            self.omitted += 1
            return False
        self._count(rel, size)
        return True

    def _count(self, rel: str, size: int) -> None:
        self.count += 1
        self.total += size
        if (
            self.count > PROVISIONAL_LIMITS.max_file_count
            or self.total > PROVISIONAL_LIMITS.max_total_bytes
        ):
            raise ObservationScanError("Project exceeds the observation scan limits")
        language = lang_for_path(rel)
        if language and _get_parser(language) is None:
            raise ObservationScanError(f"Required {language} parser unavailable")


def scan_observation(path: Path) -> ProjectScanResult:
    """Run the shared scanner directly without staging source or contacting a server."""
    try:
        root = _checked_root(path)
        tracked, index_omissions = _tracked_paths(root)
        if tracked is not None and not tracked and not index_omissions and _has_disk_files(root):
            raise ObservationScanError(
                "This directory has files but none are tracked by the enclosing Git repository. "
                "Run `git add` for the files to observe, or scan a tracked directory."
            )
        selector = _Selector(root, tracked)
        scan = ProjectScanner().scan(root, select=selector)
        # Index entries excluded by the scanner itself (for example under build/)
        # are also observable in Git mode, without enumerating those directories.
        scan.omitted_files = (
            selector.omitted
            if tracked is None
            else index_omissions + len(tracked) - selector.count
        )
        return scan
    except ObservationScanError:
        raise
    except (OSError, ScanReadError, ValueError) as exc:
        raise ObservationScanError(f"Could not scan project: {exc}") from exc
