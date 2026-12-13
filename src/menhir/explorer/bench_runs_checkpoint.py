"""Checkpoint parsing and run discovery.

Part of menhir.explorer.bench_runs; re-exported by that facade.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from menhir.explorer.bench_runs_core import logger
from menhir.explorer.bench_runs_helpers import (
    _safe_int, _safe_score, _is_safe_component, _read_json,
)

def _parse_checkpoint_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(rec, dict):
        return None
    result = rec.get("result")
    if isinstance(result, dict):
        task_id = str(result.get("task_id") or rec.get("task_id") or "")
        correct = bool(result.get("correct"))
        raw_score = result.get("score")
        score = _safe_score(raw_score, correct)
        return {
            "arm": str(rec.get("arm", "")),
            "task_id": task_id,
            "correct": correct,
            "score": score,
            "input_tokens": _safe_int(result.get("input_tokens")),
            "output_tokens": _safe_int(result.get("output_tokens")),
            "response_text": str(result.get("response_text", "")),
            "recalled": str(result.get("recalled", "")),
            "gold": str(result.get("gold", "")),
            "question": str(result.get("question", "")),
        }
    correct = bool(rec.get("correct"))
    raw_score = rec.get("score")
    score = _safe_score(raw_score, correct)
    return {
        "arm": str(rec.get("arm", "")),
        "task_id": str(rec.get("task_id", "")),
        "correct": correct,
        "score": score,
        "input_tokens": _safe_int(rec.get("input_tokens")),
        "output_tokens": _safe_int(rec.get("output_tokens")),
        "response_text": str(rec.get("response_text", "")),
        "recalled": str(rec.get("recalled", "")),
        "gold": str(rec.get("gold", "")),
        "question": str(rec.get("question", "")),
    }


def _read_checkpoint_scores(path: Path) -> dict[str, list[dict[str, Any]]]:
    scores: dict[str, list[dict[str, Any]]] = {}
    if path.is_symlink():
        return scores
    if not path.exists():
        return scores
    try:
        raw = path.read_text(encoding="utf-8")
        raw = raw.strip()
        if not raw:
            return scores
        if raw.startswith("["):
            try:
                records = json.loads(raw)
                if isinstance(records, list):
                    for rec in records:
                        parsed = _parse_checkpoint_record(rec)
                        if parsed and parsed["task_id"]:
                            ns = parsed["task_id"]
                            if not ns.startswith("lme-"):
                                ns = f"lme-{ns}"
                            scores.setdefault(ns, []).append(parsed)
                    return scores
            except json.JSONDecodeError:
                pass
        for line in raw.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            parsed = _parse_checkpoint_record(rec)
            if parsed and parsed["task_id"]:
                ns = parsed["task_id"]
                if not ns.startswith("lme-"):
                    ns = f"lme-{ns}"
                scores.setdefault(ns, []).append(parsed)
    except OSError as exc:
        logger.debug("Could not read checkpoint %s: %s", path, exc)
    return scores


def _safe_resolve(root: Path, *parts: str) -> Path | None:
    """Resolve *parts* under *root*; return the resolved path.

    Rejects if any intermediate component is a symlink, if the result
    escapes *root*, or if the result does not exist.
    Returns None on rejection.
    """
    root_resolved = root.resolve()
    # Build the path one component at a time, rejecting symlinks at every step.
    current = root_resolved
    for part in parts:
        candidate = current / part
        if candidate.is_symlink():
            logger.warning("Symlink rejected at %s/%s", current, part)
            return None
        current = candidate
    final = current.resolve()
    if final.is_symlink():
        logger.warning("Final resolved path is a symlink: %s", final)
        return None
    try:
        final.relative_to(root_resolved)
    except ValueError:
        logger.warning("Path escapes root: %s", final)
        return None
    if not final.exists():
        return None
    return final


def _discover_run_dirs(results_root: Path) -> dict[str, Path]:
    """Discover run directories mapping run_id -> relative path from root.

    Rejects symlinked entries. Duplicate run IDs are logged as ambiguous
    and both are excluded.
    """
    if not results_root.is_dir() or results_root.is_symlink():
        return {}
    root_resolved = results_root.resolve()
    found: dict[str, list[Path]] = {}

    for entry in sorted(root_resolved.iterdir()):
        if entry.is_symlink():
            continue
        if not entry.is_dir():
            continue
        if not _is_safe_component(entry.name):
            continue
        # Pattern 1: direct subdirectory
        manifest = _read_json(entry / "manifest.json")
        if isinstance(manifest, list):
            rid = entry.name
            rel = Path(entry.name)
            found.setdefault(rid, []).append(rel)
            continue
        # Pattern 2: one level deeper
        for sub in sorted(entry.iterdir()):
            if sub.is_symlink():
                continue
            if not sub.is_dir():
                continue
            if not _is_safe_component(sub.name):
                continue
            sub_manifest = _read_json(sub / "manifest.json")
            if isinstance(sub_manifest, list):
                rid = sub.name
                rel = Path(entry.name) / sub.name
                found.setdefault(rid, []).append(rel)

    # Exclude ambiguous duplicates
    result: dict[str, Path] = {}
    for rid, paths in found.items():
        if len(paths) > 1:
            logger.warning("Ambiguous run_id %r found at %s; excluding both", rid, paths)
            continue
        result[rid] = paths[0]

    return result


def _read_provenance(provenance_path: Path) -> dict[str, Any]:
    data = _read_json(provenance_path)
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
        return data[0]
    return {}
