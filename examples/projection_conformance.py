"""Reusable namespace and erasure checks for a trusted projection extension."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import uuid4


async def verify_scoped_erasure(
    *,
    put: Callable[[str, str, str], None],
    erase: Callable[[str, str], None],
    current: Callable[[str], tuple[str, ...]],
    assert_erased: Callable[[str, str, tuple[str, ...]], None],
    timeout_s: float = 45,
) -> None:
    """Exercise a running host against disposable storage through author-supplied operations.

    Each callback uses the supplied namespace and the same author-selected target.
    `put` replaces the value for one record ID. `current` returns projected marker
    values in sorted order. `assert_erased` checks that the given record and all
    supplied values are absent from source storage and historical Views.
    """
    run_id = uuid4().hex
    alpha, beta = f"conformance-{run_id}-a", f"conformance-{run_id}-b"
    original, revised = f"{run_id}-original", f"{run_id}-revised"
    survivor, other = f"{run_id}-survivor", f"{run_id}-other-namespace"

    async def expect(namespace: str, *values: str) -> None:
        expected = tuple(sorted(values))
        observed: tuple[str, ...] = ()
        try:
            async with asyncio.timeout(timeout_s):
                while True:
                    observed = await asyncio.to_thread(current, namespace)
                    if observed == expected:
                        return
                    await asyncio.sleep(0.05)
        except TimeoutError as exc:
            raise AssertionError(f"{namespace}: expected {expected}, observed {observed}") from exc

    await asyncio.to_thread(put, alpha, "shared", original)
    await asyncio.to_thread(put, alpha, "survivor", survivor)
    await asyncio.to_thread(put, beta, "shared", other)
    await expect(alpha, original, survivor)
    await expect(beta, other)

    await asyncio.to_thread(put, alpha, "shared", revised)
    await expect(alpha, revised, survivor)
    await expect(beta, other)

    await asyncio.to_thread(erase, alpha, "shared")
    await expect(alpha, survivor)
    await expect(beta, other)
    await asyncio.to_thread(assert_erased, alpha, "shared", (original, revised))
