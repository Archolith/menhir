"""Safe scalar parsing and bench dataclasses.

Part of menhir.explorer.bench_runs; re-exported by that facade.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from menhir.explorer.bench_runs_core import logger, _SAFE_COMPONENT

def _safe_int(value: object, default: int = 0) -> int:
    """Coerce *value* to int, returning *default* for None, empty, or malformed."""
    import math
    if value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            if not math.isfinite(value):
                return default
            return int(value)
        except (OverflowError, ValueError, TypeError):
            return default
    try:
        return int(str(value))
    except (ValueError, TypeError, OverflowError):
        return default


def _safe_score(raw_score: object, correct: bool) -> float:
    """Coerce a checkpoint score to a finite float; fall back to *correct*."""
    import math
    fallback = 1.0 if correct else 0.0
    if raw_score is None:
        return fallback
    try:
        value = float(raw_score)  # type: ignore[arg-type]
    except (ValueError, TypeError, OverflowError):
        logger.debug("Malformed checkpoint score %r; using correct flag", raw_score)
        return fallback
    return value if math.isfinite(value) else fallback


def _is_safe_component(component: str) -> bool:
    return bool(_SAFE_COMPONENT.match(component))


def _read_json(path: Path) -> dict[str, Any] | list[Any] | None:
    if path.is_symlink():
        logger.warning("Rejecting symlinked artifact: %s", path)
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as exc:
        logger.debug("Could not read %s: %s", path, exc)
        return None


@dataclass
class BenchScore:
    arm: str = ""
    correct: bool = False
    score: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    response_text: str = ""
    recalled: str = ""
    gold: str = ""
    question: str = ""


@dataclass
class BenchTask:
    namespace: str = ""
    question_id: str = ""
    question: str = ""
    answer: str = ""
    question_type: str = ""
    turns: int = 0
    typed_assertions: int = 0
    scalar_views: int = 0
    turn_evidence: int = 0
    scalar_llm_calls: int = 0
    scalar_consolidated: bool = False
    ready: bool = False
    failed_remaining: int = 0
    graph_available: bool | None = None
    scores: list[BenchScore] = field(default_factory=list)
    source_warning: str | None = None
    primary_outcome: str | None = None  # "PASSED", "FAILED", or "NOT SCORED"


@dataclass
class BenchRun:
    run_id: str = ""
    label: str = ""
    source: str = ""
    variant: str = ""
    model: str = ""
    total_items: int = 0
    completed_items: int = 0
    tasks: list[BenchTask] = field(default_factory=list)
    arms: dict[str, dict[str, Any]] = field(default_factory=dict)
    started_at: str = ""
    menhir_commit: str = ""
    bench_commit: str = ""
    arm: str = ""
    is_active: bool = False
    source_warning: str | None = None
    attempts: int = 0
    noncanonical: bool = False
    resumed: bool = False
    phases: list[dict[str, Any]] = field(default_factory=list)
    harness_exit: int | None = None
    graph_source_run_id: str | None = None
    live_graph_source_run_id: str | None = None
    source_graph_reused: bool = False
    reingested: bool = False
    graph_container: str = ""
    graph_volume: str = ""
    fixture_sha256: str = ""
    fixture_count: int = 0
    namespace_prefix: str = ""


def _primary_outcome(scores: list[BenchScore]) -> str | None:
    """Determine the primary outcome pill for a task.

    Selection rule: prefer the score whose arm is ``menhir_recall``;
    otherwise the first scored arm that is not ``no_memory``; if none
    exist return ``NOT SCORED``.
    """
    if not scores:
        return "NOT SCORED"
    candidate: BenchScore | None = None
    for s in scores:
        if s.arm == "menhir_recall":
            candidate = s
            break
    if candidate is None:
        for s in scores:
            if s.arm != "no_memory":
                candidate = s
                break
    if candidate is None:
        return "NOT SCORED"
    return "PASSED" if candidate.correct else "FAILED"
