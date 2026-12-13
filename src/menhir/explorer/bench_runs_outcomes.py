"""Outcome filtering helpers and the default provider factory.

Part of menhir.explorer.bench_runs; re-exported by that facade.
"""

from __future__ import annotations

import os
from menhir.explorer.bench_runs_core import logger, VALID_OUTCOMES, _OUTCOME_PARAM_MAP
from menhir.explorer.bench_runs_catalog import BenchRunCatalog
from menhir.explorer.bench_runs_helpers import BenchTask

_CACHED_CATALOG: BenchRunCatalog | None = None


def _filtered_task_ids(tasks: list[BenchTask], outcome: str | None) -> list[str]:
    """Return namespace list for tasks matching *outcome* category.

    ``outcome`` is one of ``"all"``, ``"passed"``, ``"failed"``, ``"unscored"``,
    or ``None`` (treated as ``"all"``).
    """
    if not outcome or outcome == "all":
        return [t.namespace for t in tasks]
    target = outcome.upper()
    target = "NOT SCORED" if target == "UNSCORED" else target
    return [t.namespace for t in tasks if (t.primary_outcome or "NOT SCORED") == target]


def _nav_neighbors(
    ordered: list[str],
    current: str,
) -> tuple[str | None, str | None]:
    """Return (prev_ns, next_ns) within *ordered* list around *current*."""
    try:
        idx = ordered.index(current)
    except ValueError:
        return None, None
    prev_ns = ordered[idx - 1] if idx > 0 else None
    next_ns = ordered[idx + 1] if idx < len(ordered) - 1 else None
    return prev_ns, next_ns


def _outcome_counts(tasks: list[BenchTask]) -> dict[str, int]:
    passed = sum(1 for t in tasks if t.primary_outcome == "PASSED")
    failed = sum(1 for t in tasks if t.primary_outcome == "FAILED")
    unscored = sum(1 for t in tasks if t.primary_outcome is None or t.primary_outcome == "NOT SCORED")
    return {"total": len(tasks), "passed": passed, "failed": failed, "unscored": unscored}


def _outcome_from_primary(primary: str | None) -> str:
    """Map a task's ``primary_outcome`` value to a filter param.

    ``"PASSED"`` → ``"passed"``, ``"FAILED"`` → ``"failed"``,
    ``"NOT SCORED"`` or ``None`` → ``"unscored"``.
    """
    if primary:
        mapped = _OUTCOME_PARAM_MAP.get(primary)
        if mapped:
            return mapped
    return "unscored"


def _normalize_outcome(raw: str | None) -> str:
    """Normalize *raw* to one of ``all``, ``failed``, ``passed``, ``unscored``.

    Invalid or missing values default to ``"all"``.
    """
    if raw and raw.strip() in VALID_OUTCOMES:
        return raw.strip()
    return "all"


def default_bench_run_provider() -> BenchRunCatalog:
    """Create a BenchRunCatalog from environment variables.

    Reads:
    - ``MENHIR_BENCH_RESULTS_ROOT`` — required. Path to results directory.
    - ``MENHIR_BENCH_ACTIVE_RUN_ID`` — optional active run ID.

    Returns a catalog that reports empty results when the env var is not set,
    so callers can display a clear configuration message.
    """
    global _CACHED_CATALOG
    if _CACHED_CATALOG is not None:
        return _CACHED_CATALOG

    results_root = os.environ.get("MENHIR_BENCH_RESULTS_ROOT")
    if not results_root or not results_root.strip():
        logger.warning(
            "MENHIR_BENCH_RESULTS_ROOT is not set. Benchmark catalog will be empty. "
            "Set this env var to the archolith-bench results directory."
        )
        _CACHED_CATALOG = BenchRunCatalog(results_root=None, active_run_id=None)
        return _CACHED_CATALOG

    active_run_id = os.environ.get("MENHIR_BENCH_ACTIVE_RUN_ID")
    if active_run_id and not active_run_id.strip():
        active_run_id = None

    _CACHED_CATALOG = BenchRunCatalog(results_root=results_root, active_run_id=active_run_id)
    return _CACHED_CATALOG
