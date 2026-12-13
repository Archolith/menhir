"""Run identity and provenance lookup.

Part of menhir.explorer.bench_runs; re-exported by that facade.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from menhir.explorer.bench_runs_core import _IDENTITY_FIELDS

def _get_identity(provenance: dict[str, Any]) -> dict[str, Any]:
    """Resolve identity, merging latest_attempt fields over top-level identity.

    In the current provenance schema, latest_attempt carries identity fields
    directly (menhir_commit, bench_commit, variant, etc.) rather than under
    a nested .identity key. Fields from latest_attempt win over top-level.
    """
    base: dict[str, Any] = {}
    identity = provenance.get("identity")
    if isinstance(identity, dict):
        for k in _IDENTITY_FIELDS:
            if k in identity:
                base[k] = identity[k]
    latest = provenance.get("latest_attempt")
    if isinstance(latest, dict):
        for k in _IDENTITY_FIELDS:
            if k in latest:
                base[k] = latest[k]
    return base


def _get_provenance_value(provenance: dict[str, Any], key: str) -> Any:
    """Resolve a provenance field with latest-attempt precedence.

    Run writers have used three placements over time: top-level fields, the nested
    ``identity`` object, and direct fields on ``latest_attempt``. Read all three,
    while retaining the same latest-attempt precedence as ``_get_identity``.
    """
    value = provenance.get(key)
    identity = provenance.get("identity")
    if isinstance(identity, dict) and key in identity:
        value = identity[key]
    latest = provenance.get("latest_attempt")
    if isinstance(latest, dict) and key in latest:
        value = latest[key]
    return value


def _find_checkpoint_files(run_dir: Path) -> list[Path]:
    """Find checkpoint score files, rejecting symlinks."""
    results: list[Path] = []
    for pat in (".checkpoint_*.jsonl",):
        for cp in run_dir.glob(pat):
            if not cp.is_symlink():
                results.append(cp)
    for child in run_dir.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        for pat in (".checkpoint_*.jsonl",):
            for cp in child.glob(pat):
                if not cp.is_symlink():
                    results.append(cp)
    rm = run_dir / "run_manifest.json"
    if rm.exists() and not rm.is_symlink():
        results.append(rm)
    return results
