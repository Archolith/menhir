"""Bounded, deterministic OracleExecutor (R4) — the menhir production interface.

Oracle separation is only useful if it stays fast AND deterministic. This executor fans
oracle evaluation out across a bounded async pool (so one slow IO/model oracle does not
dominate wall time) while guaranteeing the invariant that matters:

    parallel oracle execution must NOT make ranking nondeterministic.

Determinism is structural: results are grouped by candidate and reduced in a FIXED order
(candidate id, then the executor's stable oracle priority), AFTER the concurrent gather —
so execution order never affects the output. Oracles are read-only pure functions (the
CandidateMemory metadata is an immutable mapping), so concurrent vs sequential yields
identical results; ``max_concurrency`` only bounds resource use.

Beyond the bench prototype this adds: real bounded concurrency (semaphore), a per-oracle
timeout that degrades to a neutral result (missing != falsity), and a query-snapshot
prefetch seam (commit range / dependency cone / bulk metadata) so oracles read a prepared
snapshot instead of fetching the world.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from weakref import WeakValueDictionary

from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.domain.oracles import (
    BatchRetrievalOracle,
    CandidateMemory,
    OracleResult,
    QueryContext,
    RetrievalOracle,
)
from menhir.domain.query_privacy import withheld_exc_info
from menhir.services.retrieval_oracles import is_inline_oracle

logger = logging.getLogger(__name__)

# A prefetch hook: given the query + candidates, prepare a shared snapshot (commit range,
# dependency cone, bulk metadata) the oracles will read. Returns enriched candidates.
PrefetchFn = Callable[[QueryContext, list[CandidateMemory]], Awaitable[list[CandidateMemory]]]


_SYNC_WORKER_LIMIT = 16
_loop_slots: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakValueDictionary()
_active_workers: set[asyncio.Task[OracleResult]] = set()


def _sync_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _loop_slots.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(_SYNC_WORKER_LIMIT)
        _loop_slots[loop] = slots
    return slots


async def _run_sync(
    oracle: RetrievalOracle, query: QueryContext, candidate: CandidateMemory,
    local_slots: asyncio.Semaphore,
) -> OracleResult:
    global_slots = _sync_slots()
    await local_slots.acquire()
    try:
        await global_slots.acquire()
    except BaseException:
        local_slots.release()
        raise

    def work() -> OracleResult:
        # Copy in the worker so extension data preparation is included in the budget.
        snapshot = CandidateMemory(candidate.id, candidate.content, candidate.metadata)
        return oracle.evaluate(query, snapshot)

    def release(task: asyncio.Task[OracleResult]) -> None:
        _active_workers.discard(task)
        global_slots.release()
        local_slots.release()
        if not task.cancelled():
            task.exception()  # Retrieve late failures after the waiter has left.

    task = asyncio.create_task(asyncio.to_thread(work))
    _active_workers.add(task)
    task.add_done_callback(release)
    # The caller can time out/cancel without cancelling the worker or releasing its credit.
    return await asyncio.shield(task)


async def _run_batch_with_slot(
    oracle: BatchRetrievalOracle, query: QueryContext, candidates: list[CandidateMemory],
    slots: asyncio.Semaphore,
) -> dict[str, OracleResult]:
    async with slots:
        snapshots = [CandidateMemory(c.id, c.content, c.metadata) for c in candidates]
        return await oracle.evaluate_batch(query, snapshots)


def _neutral(
    oracle: RetrievalOracle | BatchRetrievalOracle, note: str, *, failed: bool = False,
) -> OracleResult:
    return OracleResult.neutral(
        oracle.name, note=note, failed=failed,
        source_family=getattr(oracle, "source_family", oracle.name),
    )


def _checked(result: object, name: str) -> OracleResult:
    if not isinstance(result, OracleResult) or result.oracle != name:
        raise ValueError("oracle returned invalid evidence")
    return result


def _unique_candidates(candidates: list[CandidateMemory]) -> list[CandidateMemory]:
    # Keep the first row; evaluating duplicates would count the same evidence twice.
    by_id: dict[str, CandidateMemory] = {}
    for candidate in candidates:
        by_id.setdefault(candidate.id, candidate)
    return list(by_id.values())


def _batch_rows(
    oracle: BatchRetrievalOracle, candidates: list[CandidateMemory], by_id: object,
) -> list[tuple[str, OracleResult]]:
    if not isinstance(by_id, Mapping):
        raise ValueError("batch oracle must return an evidence mapping")
    rows = []
    for candidate in candidates:
        if candidate.id not in by_id:
            result = _neutral(oracle, "not scored")
        else:
            try:
                result = _checked(by_id[candidate.id], oracle.name)
            except (TypeError, ValueError, KeyError):
                result = _neutral(oracle, "invalid batch evidence", failed=True)
        rows.append((candidate.id, result))
    return rows


class OracleExecutor:
    """Evaluate every (candidate, oracle) pair under a concurrency bound, reduce deterministically."""

    def __init__(
        self,
        oracles: list[RetrievalOracle],
        *,
        max_concurrency: int = 16,
        per_oracle_timeout_s: float = 5.0,
        prefetch: PrefetchFn | None = None,
        batch_oracles: list[BatchRetrievalOracle] | None = None,
        batch_timeout_s: float = 10.0,
    ) -> None:
        if not oracles:
            raise ValueError("OracleExecutor needs at least one oracle")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        for timeout in (per_oracle_timeout_s, batch_timeout_s):
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("oracle timeout must be finite and positive")
        self.oracles = tuple(oracles)
        self.max_concurrency = max_concurrency
        self.per_oracle_timeout_s = per_oracle_timeout_s
        self.prefetch = prefetch
        # Batch oracles run once per recall and are ordered after per-candidate evidence.
        self.batch_oracles = tuple(batch_oracles or ())
        self.batch_timeout_s = batch_timeout_s
        # Stable oracle priority order for deterministic reduction.
        names = [oracle.name for oracle in (*self.oracles, *self.batch_oracles)]
        if len(set(names)) != len(names):
            raise ValueError("oracle names must be unique")
        self._order = {name: i for i, name in enumerate(names)}

    async def evaluate(
        self, query: QueryContext, candidates: list[CandidateMemory]
    ) -> dict[str, list[OracleResult]]:
        """Return {candidate_id: [OracleResult, ...]} in deterministic order.

        Concurrency is bounded by a semaphore; a per-oracle timeout degrades to a neutral
        result. Reduction order is fixed (candidate id, then oracle priority), independent
        of which task finished first."""
        if not candidates:
            return {}
        candidates = _unique_candidates(candidates)
        if self.prefetch is not None:
            requested = {c.id for c in candidates}
            enriched = await self.prefetch(query, candidates)
            # Prefetch enriches or drops requested rows; it cannot add new candidates.
            candidates = _unique_candidates([c for c in enriched if c.id in requested])
        if not candidates:
            return {}

        sem = asyncio.Semaphore(self.max_concurrency)

        async def _run(oracle: RetrievalOracle, candidate: CandidateMemory) -> tuple[str, OracleResult]:
            try:
                if is_inline_oracle(oracle):
                    result = oracle.evaluate(query, candidate)
                else:
                    result = await await_with_backoff_aware_timeout(
                        _run_sync(oracle, query, candidate, sem),
                        timeout_s=self.per_oracle_timeout_s,
                    )
                result = _checked(result, oracle.name)
            except asyncio.TimeoutError:
                logger.warning("oracle %s timed out on candidate %s -> neutral", oracle.name, candidate.id)
                result = _neutral(oracle, "timeout", failed=True)
            except Exception as exc:  # an oracle must never break the pipeline
                logger.warning(
                    "oracle %s failed on candidate %s: %s -> neutral",
                    oracle.name, candidate.id, exc.__class__.__name__, exc_info=withheld_exc_info(exc),
                )
                result = _neutral(oracle, f"error: {exc.__class__.__name__}", failed=True)
            return candidate.id, result

        async def _run_batch(oracle: BatchRetrievalOracle) -> list[tuple[str, OracleResult]]:
            try:
                by_id = await await_with_backoff_aware_timeout(
                    _run_batch_with_slot(oracle, query, candidates, sem),
                    timeout_s=self.batch_timeout_s,
                )
                return _batch_rows(oracle, candidates, by_id)
            except asyncio.TimeoutError:
                logger.warning("batch oracle %s timed out -> neutral for all", oracle.name)
                return [(c.id, _neutral(oracle, "timeout", failed=True)) for c in candidates]
            except Exception as exc:  # a batch oracle must never break the pipeline either
                logger.warning(
                    "batch oracle %s failed: %s -> neutral for all",
                    oracle.name, exc.__class__.__name__, exc_info=withheld_exc_info(exc),
                )
                note = f"error: {exc.__class__.__name__}"
                return [(c.id, _neutral(oracle, note, failed=True)) for c in candidates]

        tasks = [_run(oracle, cand) for cand in candidates for oracle in self.oracles]
        flat, batches = await asyncio.gather(
            asyncio.gather(*tasks),
            asyncio.gather(*(_run_batch(o) for o in self.batch_oracles)),
        )
        for batch in batches:
            flat.extend(batch)

        grouped: dict[str, list[OracleResult]] = {c.id: [] for c in sorted(candidates, key=lambda c: c.id)}
        for cid, result in flat:
            grouped[cid].append(result)
        for cid in grouped:
            grouped[cid].sort(key=lambda r: self._order.get(r.oracle, len(self._order)))
        # Re-key in sorted candidate order for a deterministic dict iteration order.
        return {cid: grouped[cid] for cid in sorted(grouped)}
