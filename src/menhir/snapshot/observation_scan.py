"""Offline observation scan. The caller must explicitly encode the allowlisted projection."""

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
from menhir.snapshot.protocol import PROVISIONAL_LIMITS, normalize_bundle_path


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

        def select(file: Path, size: int | None) -> bool:
            nonlocal omitted, count, total
            rel = file.relative_to(root).as_posix()
            if tracked is not None and rel not in (directories if size is None else tracked):
                return False
            if file.is_symlink() or file.is_junction():
                omitted += 1
                return False
            verdict = policy.classify(normalize_bundle_path(rel), size or 0)
            if verdict.decision is Decision.REFUSE:
                raise ObservationScanError(f"Refused {rel}: {verdict.explanation}")
            if verdict.decision is Decision.OMIT:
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
