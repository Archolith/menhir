"""Project index, telemetry pruning, erasure compensation, and derived rederive jobs.

Part of menhir.services.scheduler_tasks; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from menhir.services.scheduler_protocols import JOB_FAILED_KEY
from menhir.services.scheduler_tasks_core import logger

_REAL_PROJECT_INDEX_PATH = Path.home() / ".claude" / "hooks" / "project-index.json"


_PROJECT_INDEX_PATH = _REAL_PROJECT_INDEX_PATH


def _is_real_index_under_pytest(target: Path) -> bool:
    """True when a pytest run is about to write the operator's real hook index.

    Code-level backstop for the conftest ``isolated_project_index`` fixture: a branch that loses the
    fixture, or a test that bypasses it, must still not replace ~/.claude/hooks/project-index.json
    with its temp projects (a watcher test once left a single pytest-tmp "shop" entry there).
    """
    if "PYTEST_CURRENT_TEST" not in os.environ:
        return False
    try:
        return target.resolve() == _REAL_PROJECT_INDEX_PATH.resolve()
    except OSError:
        return target == _REAL_PROJECT_INDEX_PATH


def _write_project_index(
    projects: list[dict[str, str]],
    *,
    index_path: Path | None = None,
) -> None:
    """Write a JSON index of ingested projects for hook scripts to read.

    Best-effort — failure is logged but never propagated. Never writes the real hook index from
    inside a pytest run.
    """
    target = index_path or _PROJECT_INDEX_PATH
    if _is_real_index_under_pytest(target):
        logger.warning("Refusing to write the real project index %s from a pytest run", target)
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        index = [
            {"name": p.get("name", ""), "root_path": p.get("root_path", "")}
            for p in projects
            if p.get("name") and p.get("root_path")
        ]
        target.write_text(
            json.dumps(index, indent=2),
            encoding="utf-8",
        )
    except Exception:
        logger.debug("Failed to write project index for hooks", exc_info=True)


async def prune_telemetry_tables(
    *, observability_days: int, diagnostic_days: int
) -> dict[str, object]:
    """Delete sidecar telemetry rows past their retention window (CF-171).

    Nothing deleted from any of the nine high-volume tables. The one pruner that existed targeted
    `memory_revisions` -- by write volume the LEAST affected table -- and was itself never wired
    until CF-166. Measured growth is ~664 bytes/row against ~30 rows per ingest, and this is the
    file six writers contend on, so the size is not merely disk: a larger file means longer WAL
    checkpoints and deeper B-trees, which lengthens exactly the CF-170 writes that block the loop.

    A tier set to 0 is skipped entirely, so an operator can disable one window without disabling
    the other. Threaded off the event loop for the same reason as its sibling.
    """
    from menhir.infrastructure.telemetry import telemetry_store

    if observability_days <= 0 and diagnostic_days <= 0:
        return {"pruned": {}, "skipped": "both tiers disabled"}

    deleted = await asyncio.to_thread(
        telemetry_store.prune_telemetry_tables,
        observability_days=observability_days if observability_days > 0 else 10**6,
        diagnostic_days=diagnostic_days if diagnostic_days > 0 else 10**6,
    )
    total = sum(deleted.values())
    if total:
        logger.info(
            "Pruned %d telemetry row(s) across %d table(s): %s",
            total,
            len(deleted),
            ", ".join(f"{t}={n}" for t, n in sorted(deleted.items())),
        )
    return {"pruned": deleted, "total": total}


async def erasure_twin_compensation(graph_adapter: object, *, limit: int = 50) -> dict[str, object]:
    """Erase Graphiti twins orphaned by an erase that raced enrichment."""
    from menhir.services.erasure_compensation import sweep_erased_twin_compensations

    return await asyncio.to_thread(
        sweep_erased_twin_compensations, graph_adapter, limit=limit
    )


async def erasure_fence_orphans(graph_adapter: object) -> dict[str, object]:
    """Release ``erasing_ops`` an erase left behind when its own fence release failed (CF-324).

    Then rebuild the scalar Views whose erase receipts are still pending. The only other scheduled
    rebuild is the scalar job, which runs only when scalar processing is on. A rebuild that raises
    keeps ``released`` and marks the run failed. A release that raises still fails the run, after
    the rebuild.
    """
    from menhir.services.erasure_coordinator import ErasureCoordinator

    def _run() -> dict[str, object]:
        result: dict[str, object] = {"released": [], "views_repaired": 0, "views_failed": 0}
        try:
            released = ErasureCoordinator(
                graph_adapter=graph_adapter).release_orphaned_erasing_ops()
            result["released"] = list(released)
        finally:
            _rebuild(result)
        return result

    def _rebuild(result: dict[str, object]) -> None:
        repair = getattr(graph_adapter, "repair_erased_projections", None)
        if callable(repair):
            try:
                counts = repair()
                result["views_repaired"] = counts["repaired"]
                result["views_failed"] = counts["failed"]
            except Exception as exc:  # noqa: BLE001
                logger.warning("erased view rebuild failed: %s", type(exc).__name__)
                result[JOB_FAILED_KEY] = True
                result["error_type"] = type(exc).__name__

    return await asyncio.to_thread(_run)


async def erasure_retry(
    graph_adapter: object, *, should_stop: Callable[[], bool]
) -> dict[str, object]:
    """Retry unfinished erases (ADR 0028 decision 6), off the event loop."""
    from menhir.services.erasure_retry import run_erasure_retries

    return await asyncio.to_thread(run_erasure_retries, graph_adapter, should_stop=should_stop)


async def sidecar_compaction() -> dict[str, object]:
    """VACUUM + wal_checkpoint(TRUNCATE) the telemetry sidecar and stamp compacted erasure ops.

    Threaded off the event loop: VACUUM rewrites the whole file. A busy result is a normal
    retry-next-run outcome, not a failure.
    """
    from menhir.services.sidecar_compaction import run_sidecar_compaction

    return await asyncio.to_thread(run_sidecar_compaction)


async def derived_rederive(
    graph_adapter: object, llm: object, *, limit: int = 25, embedder: object | None = None
) -> dict[str, object]:
    """Re-derive facts/entities an erasure flagged; recall hides their text until then."""
    from menhir.services.derived_rederive import run_derived_rederive

    return await run_derived_rederive(graph_adapter, llm, limit=limit, embedder=embedder)


async def prune_telemetry_revisions(*, retention_days: int) -> dict[str, object]:
    """Delete `memory_revisions` rows past the retention window.

    This job exists because the control it drives did not. `prune_old_revisions` was written,
    fully unit-tested, and never called from production: `grep` found its definition and six
    test references, and nothing else. The setting that is supposed to configure it,
    `MENHIR_REVISION_RETENTION_DAYS`, was parsed into `revision_retention_days` and then read
    nowhere. Meanwhile the operator runbook stated, as fact, that the window was enforced and
    configurable. Three independent failures of one control, and a document asserting it worked.

    Threaded off the event loop: the store does synchronous SQLite with a commit, and the
    sidecar is shared by seven writers.
    """
    from menhir.infrastructure.telemetry import telemetry_store

    days = max(1, int(retention_days))
    deleted = await asyncio.to_thread(
        telemetry_store.prune_old_revisions, retention_days=days
    )
    if deleted:
        logger.info(
            "Pruned %d memory_revisions row(s) older than %d day(s)", deleted, days
        )
    return {"retention_days": days, "rows_deleted": int(deleted)}
