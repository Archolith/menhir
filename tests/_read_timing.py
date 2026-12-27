"""Time a database read for a "stays bounded at scale" assertion.

One read can take seconds on a shared CI runner (query planning, a pause in the database), so a
bound on a single read fails at random. A read that really grew with the data is slow every time,
so the fastest of a few reads still catches it.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

READS = 3


def fastest_read[T](read: Callable[[], T]) -> tuple[T, float]:
    """Run ``read`` ``READS`` times; return the fastest run's result and its seconds."""
    runs: list[tuple[T, float]] = []
    for _ in range(READS):
        started = time.perf_counter()
        result = read()
        runs.append((result, time.perf_counter() - started))
    return min(runs, key=lambda run: run[1])


async def fastest_async_read[T](read: Callable[[], Awaitable[T]]) -> tuple[T, float]:
    """Async form of :func:`fastest_read`."""
    runs: list[tuple[T, float]] = []
    for _ in range(READS):
        started = time.perf_counter()
        result = await read()
        runs.append((result, time.perf_counter() - started))
    return min(runs, key=lambda run: run[1])
