"""Personal-memory consolidation job.

Part of menhir.services.scheduler_tasks; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from typing import Callable
from uuid import uuid4
from menhir.infrastructure import consolidation_audit as _audit
from menhir.services.counting_consolidation import (
    CountingConsolidationConfig, effective_counting_perceiver_version, run_counting_consolidation, sweep_counting_flag_state,
)
from menhir.services.lane_outcomes import lane_outcomes
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig, run_scalar_consolidation, select_scalar_targets,
)
from menhir.services.scheduler_protocols import SchedulerGraphAdapter
from menhir.services.scheduler_tasks_core import logger

class _CallCounter:
    """Wraps an llm_complete seam to count invocations, so a per-run budget can stop the batch
    between namespaces (resumable: unprocessed dirty namespaces stay dirty for the next run)."""

    def __init__(self, fn: "Callable[[str, str], str]") -> None:
        self._fn = fn
        self.calls = 0

    def __call__(self, system: str, user: str) -> str:
        self.calls += 1
        return self._fn(system, user)


async def consolidate_personal_memory(
    graph_adapter: SchedulerGraphAdapter,
    *,
    llm_complete: "Callable[[str, str], str]",
    embed: Callable[[str], "list[float] | None"] | None = None,
    namespaces: "list[str] | None" = None,
    k: int = 3,
    threshold: float = 1.0,
    call_budget: int | None = None,
    source: str = "perception",
    max_namespaces: int = 200,
    enable_scalar_state: bool = False,
    scalar_state_perceiver_version: str = "v1",
    scalar_reconcile_attribute: bool = True,
    scalar_reconcile_scope: bool = True,
    scalar_reconcile_subject: bool = True,
    scalar_threshold: float | None = None,
    scalar_batch_size: int = 500,
    scalar_repair_limit: int = 200,
    scalar_lineage_limit: int = 5000,
    scalar_embed_version: str | None = None,
    scalar_history_enabled: bool = False,
    scalar_approximate_enabled: bool = False,
    scalar_evaluation_receipts_enabled: bool = False,
    enable_counting: bool = False,
    counting_perceiver_version: str = "v1",
    counting_lease_seconds: int = 900,
    counting_extract_v2: bool = True,
    counting_match: bool = True,
) -> dict[str, object]:
    """Run the scalar and counting consolidation lanes over their dirty namespaces.
    Blocking (k-sample LLM + Neo4j) so it runs on a worker thread. Budget-capped and resumable:
    each lane keeps its own watermark. (The consolidation counter lane was removed 2026-10-28; see
    branch archive/consolidation-counter-2026-10-28.)"""
    # Ambient correlation id for this pass, so every nested emit (perception, fold, view write,
    # reconcile) replays together. Propagates into the `_run` worker thread via asyncio.to_thread.
    _audit.begin_pass()
    pass_details: dict[str, object] = {
        "source": source, "k": k,
        "namespaces": (list(namespaces) if namespaces is not None else None),
        "scalar_state": enable_scalar_state,
        "scalar_perceiver_version": scalar_state_perceiver_version if enable_scalar_state else None,
        "scalar_threshold": scalar_threshold if enable_scalar_state else None,
    }
    # Counting only runs with scalars on; off keeps the pass payload byte-identical.
    enable_counting = bool(enable_counting and enable_scalar_state)
    if enable_counting:
        pass_details["counting"] = True
        pass_details["counting_perceiver_version"] = effective_counting_perceiver_version(
            counting_perceiver_version, counting_extract_v2, match=counting_match)
    _audit.audit("pass", "start", details=pass_details)
    from menhir.services.perception import Episode

    # C.4.3 typed-scalar shadow path selects its OWN dirty set (independent, version-stamped
    # :ScalarConsolidationWatermark cursor). An explicit `namespaces` override applies to all paths;
    # otherwise scalar backfills every namespace with episodes beyond its cursor for this
    # perceiver_version.
    scalar_targets: "list[str] | None" = None
    if enable_scalar_state:
        scalar_targets = await select_scalar_targets(
            graph_adapter,
            namespaces=namespaces,
            perceiver_version=scalar_state_perceiver_version,
            max_namespaces=max_namespaces,
        )

    def _run() -> dict[str, object]:
        counting_llm = _CallCounter(llm_complete)

        def _build_episodes(rows: list) -> "list[Episode]":
            """Rows -> Episodes, collapsing EXACT duplicate observations.

            A duplicated turn is not free: perception locates each claim by `source_key`
            (episode_uuid + span offsets), so the SAME fact restated in N duplicate episodes becomes
            N competing source claims. Each k-sample quotes whichever copy it happened to read, so
            the votes scatter and no single source_key can reach `threshold=1.0` -- a perfectly
            perceived claim becomes unprovable. Measured on the LME corpus: 37.7% of user episodes
            are exact duplicates, present in all 78 namespaces.

            The key is (body, valid_at) -- the same text at the SAME instant is one observation
            ingested twice. The same text at a DIFFERENT time is a genuine repeated observation and
            is KEPT (90 such rows in that corpus), because collapsing it would erase a real
            restatement. The FIRST occurrence wins: rows arrive oldest-first, so provenance binds to
            the original statement rather than a re-ingested copy.

            Deduping HERE (the rows -> Episode transform) and not in the query is deliberate: the
            caller advances the scalar cursor from `rows`, not from the returned episodes, so a
            dropped duplicate is still passed over. Dropping it in the query would leave it forever
            beyond the cursor and the namespace permanently dirty.

            Scope note: dedup is per CALL, so it collapses duplicates within one page. Duplicates
            split across pages survive; that is bounded by `scalar_batch_size` and acceptable.
            """
            eps: list[Episode] = []
            seen: set[tuple[str, str]] = set()
            for r in rows:
                raw = str(r.get("content") or "")
                body = raw.strip()[:2000]
                if len(body) < 8:
                    continue
                stamp = str(r.get("valid_at") or "")
                if (body, stamp) in seen:
                    continue
                seen.add((body, stamp))
                eps.append(Episode(uuid=str(r["uuid"]), content=f"[{stamp[:10]}] {body}"))
            return eps

        result: dict[str, object] = {"llm_calls": counting_llm.calls}
        #: (namespace, subject) the flag sweep left unrebuilt; the counting lane may still clear them.
        sweep_unrebuilt: set[tuple[str, str]] = set()

        # Scalar consolidation is independently dirty-tracked but shares this run's counting LLM,
        # so the configured budget remains global across the scalar and counting phases.
        if enable_scalar_state:
            scalar_start_calls = counting_llm.calls
            result.update(
                run_scalar_consolidation(
                    graph_adapter,
                    scalar_targets=scalar_targets or [],
                    namespaces=namespaces,
                    counting_llm=counting_llm,
                    build_episodes=_build_episodes,
                    k=k,
                    # The scalar pass may run at its OWN agreement threshold.
                    threshold=(threshold if scalar_threshold is None else scalar_threshold),
                    call_budget=call_budget,
                    embed=embed,
                    config=ScalarConsolidationConfig(
                        perceiver_version=scalar_state_perceiver_version,
                        batch_size=scalar_batch_size,
                        repair_limit=scalar_repair_limit,
                        lineage_limit=scalar_lineage_limit,
                        embed_version=scalar_embed_version,
                        scalar_history_enabled=scalar_history_enabled,
                        approximate_enabled=scalar_approximate_enabled,
                        evaluation_receipts_enabled=scalar_evaluation_receipts_enabled,
                        reconcile_attribute=scalar_reconcile_attribute,
                        reconcile_scope=scalar_reconcile_scope,
                        reconcile_subject=scalar_reconcile_subject,
                    ),
                )
            )
            result["scalar_llm_calls"] = counting_llm.calls - scalar_start_calls
            # Kill switch / re-enable: rebuild Views for namespaces whose counting flag marker
            # disagrees with the flag now. No LLM calls; no markers means nothing to do.
            sweep = sweep_counting_flag_state(
                graph_adapter,
                enabled=enable_counting,
                namespaces=namespaces,
                scalar_history_enabled=scalar_history_enabled,
                match=bool(enable_counting and counting_match),
                rebuilds_failed=sweep_unrebuilt,
            )
            # Keys only when the sweep did something, so the counting-off payload is unchanged.
            if any(sweep.values()):
                result.update(sweep)
            if sweep_unrebuilt:  # the counting lane, when on, replaces this with its own total
                result["counting_rebuilds_failed"] = len(sweep_unrebuilt)
        # The counting lane builds on scalars: it runs after the scalar phase, only over
        # turns the scalar cursor has passed, and shares the budget (scalars first, counting last).
        # Off: no calls, no counting watermark, no counting_* result keys.
        if enable_counting:
            result.update(
                run_counting_consolidation(
                    graph_adapter,
                    namespaces=namespaces,
                    counting_llm=counting_llm,
                    build_episodes=_build_episodes,
                    k=k,
                    threshold=(threshold if scalar_threshold is None else scalar_threshold),
                    call_budget=call_budget,
                    embed=embed,
                    config=CountingConsolidationConfig(
                        perceiver_version=counting_perceiver_version,
                        extract_v2=counting_extract_v2,
                        match=counting_match,
                        scalar_perceiver_version=scalar_state_perceiver_version,
                        batch_size=scalar_batch_size,
                        max_namespaces=max_namespaces,
                        embed_version=scalar_embed_version,
                        scalar_history_enabled=scalar_history_enabled,
                        reconcile_attribute=scalar_reconcile_attribute,
                        reconcile_scope=scalar_reconcile_scope,
                        reconcile_subject=scalar_reconcile_subject,
                        lease_seconds=counting_lease_seconds,
                    ),
                    rebuilds_failed=sweep_unrebuilt,
                )
            )
        # Erasure leaves ViewProjectionRepair receipts for Views it retired; rebuild those of the
        # namespaces this pass covered, after their lanes (#170 item 5). A failure is logged and the
        # receipts stay claimable; it never fails the pass. Key present only when work was claimed.
        run_repairs = getattr(graph_adapter, "run_view_projection_repairs", None)
        repair_namespaces = sorted({str(n) for n in [*(namespaces or []), *(scalar_targets or [])] if n})
        if enable_scalar_state and repair_namespaces and callable(run_repairs):
            try:
                repairs = run_repairs(repair_namespaces, owner_id=f"consolidation:{uuid4().hex}",
                                      scalar_history_enabled=scalar_history_enabled)
            except Exception:  # noqa: BLE001 - receipts remain durable and claimable
                logger.warning("consolidation pass: view projection repair failed", exc_info=True)
                repairs = None
            if repairs and repairs.get("claimed"):
                result["view_repairs"] = {
                    key: int(repairs.get(key) or 0)
                    for key in ("claimed", "complete", "failed", "terminal_not_rebuildable",
                                "lost_claim", "refused")
                }
        # Refresh the shared call count here so API callers see the total work actually spent;
        # otherwise a scalar-only run reports zero calls even after consuming k samples.
        result["llm_calls"] = counting_llm.calls
        # Per-lane report (#170 item 4) so one lane's output cannot hide another's inactivity.
        # Only with scalar on; a counting-only pass cannot run (counting needs scalars).
        if enable_scalar_state:
            outcomes = lane_outcomes(
                result,
                enabled={"scalar": enable_scalar_state, "counting": enable_counting},
            )
            result["lane_outcomes"] = outcomes
            quiet = sorted(f"{lane}:{flag}" for lane, rep in outcomes.items()
                           for flag in ("no_output", "stalled") if rep.get(flag))
            if quiet:
                logger.info("consolidation pass: lanes without output: %s", ", ".join(quiet))
        return result

    result = await asyncio.to_thread(_run)
    _audit.audit("pass", "complete", details={
        k: v for k, v in result.items() if isinstance(v, (int, float, str, bool))
    })
    return result
