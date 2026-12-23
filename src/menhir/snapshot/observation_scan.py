"""Offline observation scan. The caller must explicitly encode the observation.

The scan is the shared ``ProjectScanner`` and nothing else decides which files are observed: the
file-selection ruleset lives in ``project_scanner_selection`` and applies to local ingest too.
This module only adds refusals that may reject a scan, never change what it selects.
"""

from __future__ import annotations

import os
from pathlib import Path

from menhir.infrastructure.polyglot_treesitter import _get_parser, lang_for_path
from menhir.infrastructure.project_scanner import (
    _MAX_FILE_BYTES,
    ProjectScanner,
    ProjectScanResult,
    ScanReadError,
    ScanSelectionRefused,
)
from menhir.snapshot.protocol import PROVISIONAL_LIMITS


class ObservationScanError(ValueError):
    """Local scan refusal. This diagnostic belongs on the client only."""


def _checked_root(path: Path) -> Path:
    root = path.resolve(strict=True)
    if not root.is_dir():
        raise ObservationScanError("Expected a project directory")
    ignore = root / ".gitignore"
    if ignore.is_symlink() or (ignore.is_file() and ignore.stat().st_size > _MAX_FILE_BYTES):
        raise ObservationScanError("Cannot safely apply .gitignore")
    return root


def _check_transfer_limits(root: Path, scan: ProjectScanResult) -> None:
    """Refuse a scan the observation protocol cannot carry or this client cannot parse."""
    if scan.files_discovered > PROVISIONAL_LIMITS.max_file_count:
        raise ObservationScanError("Project exceeds the observation scan limits")
    total = 0
    for entry in scan.files:
        total += os.path.getsize(root / entry.rel_path)
        if total > PROVISIONAL_LIMITS.max_total_bytes:
            raise ObservationScanError("Project exceeds the observation scan limits")
        language = lang_for_path(entry.rel_path)
        if language and _get_parser(language) is None:
            raise ObservationScanError(f"Required {language} parser unavailable")


def scan_observation(path: Path) -> ProjectScanResult:
    """Run the shared scanner directly without staging source or contacting a server."""
    try:
        root = _checked_root(path)
        # The observation leaves the machine with signatures, defaults and docstring lines, so a
        # file whose contents hold a key is left out of it, as the archive refuses it (#814).
        scan = ProjectScanner(check_secret_content=True).scan(root)
        _check_transfer_limits(root, scan)
        return scan
    except ObservationScanError:
        raise
    except ScanSelectionRefused as exc:
        raise ObservationScanError(str(exc)) from exc
    except (OSError, ScanReadError, ValueError) as exc:
        raise ObservationScanError(f"Could not scan project: {exc}") from exc
