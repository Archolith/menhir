"""Offline observation scan. The caller must explicitly encode the observation.

The scan is the shared ``ProjectScanner`` and nothing else decides which files are observed: the
file-selection ruleset lives in ``project_scanner_selection`` and applies to local ingest too.
This module only adds refusals that may reject a scan, never change what it selects.
"""

from __future__ import annotations

import os
from pathlib import Path

from menhir.infrastructure.polyglot_treesitter import _get_parser, lang_for_path
from menhir.infrastructure.project_scanner_core import REMOTE_MAX_KEY_FILES, REMOTE_MAX_SYMBOLS
from menhir.infrastructure.project_scanner import (
    _MAX_FILE_BYTES,
    ProjectScanner,
    ProjectScanResult,
    ScanReadError,
    ScanSelectionRefused,
    _is_data_file,
)
from menhir.snapshot.observation import ObservationTooLarge, encode_observation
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
        if _is_data_file(entry):
            continue  # listed, never parsed or sent
        total += os.path.getsize(root / entry.rel_path)
        if total > PROVISIONAL_LIMITS.max_total_bytes:
            raise ObservationScanError("Project exceeds the observation scan limits")
        language = lang_for_path(entry.rel_path)
        if language and _get_parser(language) is None:
            raise ObservationScanError(f"Required {language} parser unavailable")


def scan_observation(path: Path, *, max_symbols: int | None = None) -> ProjectScanResult:
    """Run the shared scanner directly without staging source or contacting a server."""
    try:
        root = _checked_root(path)
        scan = ProjectScanner().scan(
            root, max_files=REMOTE_MAX_KEY_FILES,
            max_symbols=REMOTE_MAX_SYMBOLS if max_symbols is None else min(max_symbols, REMOTE_MAX_SYMBOLS),
        )
        _check_transfer_limits(root, scan)
        return scan
    except ObservationScanError:
        raise
    except ScanSelectionRefused as exc:
        raise ObservationScanError(str(exc)) from exc
    except (OSError, ScanReadError, ValueError) as exc:
        raise ObservationScanError(f"Could not scan project: {exc}") from exc


#: Each retry rescans, so stop after a few. The margin absorbs symbols longer than the average.
_FIT_ATTEMPTS = 4
_FIT_MARGIN = 0.9


def encode_project(path: Path) -> bytes:
    """Scan and encode *path*, with fewer symbols when the full scan is too large to send.

    Symbols and their calls are nearly all of the bytes, so lowering their cap keeps every file,
    import and test link. The last attempt sends no symbols at all, where a refusal would index
    nothing.
    """
    max_symbols: int | None = None
    for attempt in range(1, _FIT_ATTEMPTS + 1):
        scan = scan_observation(path, max_symbols=max_symbols)
        try:
            return encode_observation(scan)
        except ObservationTooLarge as exc:
            if attempt == _FIT_ATTEMPTS or not scan.symbols:
                raise
            max_symbols = int(len(scan.symbols) * exc.fit * _FIT_MARGIN)
            if attempt == _FIT_ATTEMPTS - 1:
                max_symbols = 0
    raise AssertionError("unreachable")
