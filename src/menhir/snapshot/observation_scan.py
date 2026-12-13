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


def scan_observation(path: Path) -> ProjectScanResult:
    """Run the shared scanner directly without staging source or contacting a server."""
    try:
        root = path.resolve(strict=True)
        if not root.is_dir():
            raise ObservationScanError("Expected a project directory")
        ignore = root / ".gitignore"
        if ignore.is_symlink() or (ignore.is_file() and ignore.stat().st_size > _MAX_FILE_BYTES):
            raise ObservationScanError("Cannot safely apply .gitignore")
        tracked, index_omissions = _tracked_paths(root)
        policy = SelectionPolicy(max_file_bytes=min(PROVISIONAL_LIMITS.max_file_bytes, _MAX_FILE_BYTES))
        omitted = count = total = 0
        directories = {parent.as_posix() for name in tracked or () for parent in Path(name).parents}
        if tracked is not None and not tracked and not index_omissions and _has_disk_files(root):
            raise ObservationScanError(
                "This directory has files but none are tracked by the enclosing Git repository. "
                "Run `git add` for the files to observe, or scan a tracked directory."
            )
        listings: dict[Path, dict[str, int]] = {}

        def collides(file: Path, rel: str) -> bool:
            # Two names that map to one collision key cannot both be represented. Omitting every
            # member of the group keeps the result independent of directory enumeration order.
            parent = file.parent
            groups = listings.get(parent)
            if groups is None:
                groups = listings[parent] = {}
                prefix = "" if parent == root else parent.relative_to(root).as_posix() + "/"
                for name in os.listdir(parent):
                    sibling = prefix + name
                    if tracked is None or sibling in tracked or sibling in directories:
                        key = collision_key(sibling)
                        groups[key] = groups.get(key, 0) + 1
            return groups.get(collision_key(rel), 0) > 1

        def select(file: Path, size: int | None) -> bool:
            nonlocal omitted, count, total
            rel = file.relative_to(root).as_posix()
            if tracked is not None and rel not in (directories if size is None else tracked):
                return False
            if size is None:
                # Directories are never secrets: the file-name check does not apply to them.
                # Junctions, unrepresentable names and collisions skip the subtree, and a
                # skipped directory is not a skipped file.
                if file.is_symlink() or file.is_junction() or ":" in rel:
                    return False
                try:
                    normalize_bundle_path(rel)
                except BundlePathError:
                    return False
                if collides(file, rel):
                    return False
                verdict = policy.classify(rel + "/.", 0)
                return verdict.decision is Decision.INCLUDE
            if file.is_symlink() or file.is_junction():
                omitted += 1
                return False
            try:
                normalized = normalize_bundle_path(rel)
            except BundlePathError:
                omitted += 1
                return False
            if ":" in rel or collides(file, rel):
                omitted += 1
                return False
            verdict = policy.classify(normalized, size)
            if verdict.decision is not Decision.INCLUDE:
                # OMIT, and REFUSE for secret-named files: the file never leaves the machine
                # and the scan still succeeds. Omissions are counted, not fatal.
                omitted += 1
                return False
            if size is not None:
                count += 1
                total += size
                if count > PROVISIONAL_LIMITS.max_file_count or total > PROVISIONAL_LIMITS.max_total_bytes:
                    raise ObservationScanError("Project exceeds the observation scan limits")
                language = lang_for_path(rel)
                if language and _get_parser(language) is None:
                    raise ObservationScanError(f"Required {language} parser unavailable")
            return True

        scan = ProjectScanner().scan(root, select=select)
        # Index entries excluded by the scanner itself (for example under build/)
        # are also observable in Git mode, without enumerating those directories.
        scan.omitted_files = omitted if tracked is None else index_omissions + len(tracked) - count
        return scan
    except ObservationScanError:
        raise
    except (OSError, ScanReadError, ValueError) as exc:
        raise ObservationScanError(f"Could not scan project: {exc}") from exc
