"""Clearing failure text when a memory is erased: the worker's epoch read and the erase's plan (#895).

``infrastructure.telemetry.failure_text`` holds the rule and the SQL for the sidecar records, and
``infrastructure.episode_failure_text`` the graph statements for the message's own error.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.erasure_fence import ErasureFenceRepository
from menhir.infrastructure.telemetry import failure_text
from menhir.services.enrichment_failures import content_free_failure_text
from menhir.services.enrichment_steps_context import EnrichmentContext

logger = logging.getLogger(__name__)


async def with_failure_text_epoch(ctx: EnrichmentContext) -> EnrichmentContext:
    """Return *ctx* with its namespace's erasure epoch, read before any step loads other messages.

    An open erase counts as unreadable: the extraction may still be shown the text being erased.
    A failed read never fails the enrichment; the text is then dropped by the next erase.
    """
    if ctx.claim_fence is None:
        return ctx
    try:
        gate = await asyncio.to_thread(
            ctx.graph_adapter.backend.read_gate_fence, ctx.claim_fence.namespace_key
        )
        return ctx if gate.erasing_ops else replace(ctx, failure_text_epoch=int(gate.epoch))
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        logger.warning(
            "Could not read the erasure epoch for failure records episode_id=%s (%s)",
            ctx.episode_uuid,
            type(exc).__name__,
        )
        return ctx


@dataclass(frozen=True)
class FailureTextClear:
    """What one erase clears, read from the graph before its sidecar transaction."""

    key_epochs: Mapping[str, int] = field(default_factory=dict)
    unplaced: tuple[failure_text.UnplacedRow, ...] = ()

    def apply(self, conn: sqlite3.Connection) -> None:
        cleared = failure_text.clear_failure_text(conn, self.key_epochs, unplaced=self.unplaced)
        if cleared:
            logger.info("Memory erase cleared the text of %d failure records", cleared)


def plan_failure_text_clear(
    connect: Callable[[], sqlite3.Connection],
    fence: ErasureFenceRepository | None,
    op_id: str,
    *,
    sealed: Mapping[str, int],
    caller_namespace: str | None,
) -> FailureTextClear:
    """Clear the failed messages' own errors, and return what to clear in the sidecar.

    The result names the namespaces with their epochs, and the rows that store no namespace.

    Such a row is cleared unless its episode is known to live in another namespace, so a row nobody
    can place is cleared too.

    With no sealed namespace the target had already left the graph. Only a recorded departure then
    names its namespace; without one nothing is cleared, so a mistyped id costs no diagnostics.
    """
    if fence is None:
        return FailureTextClear()
    with contextlib.closing(connect()) as conn:
        unplaced = failure_text.unplaced_rows(conn)
        departed = set() if sealed else failure_text.departed_namespaces(conn, op_id)
    key_epochs = dict(sealed)
    if not key_epochs:
        if caller_namespace is not None:
            departed &= {normalize_namespace(caller_namespace)}
        if not departed:
            return FailureTextClear()
        key_epochs = dict(fence.bump_epochs(departed))
    # After the epochs moved: a failure written later compares them and stores reduced text.
    fence.clear_error_text(set(key_epochs), content_free_failure_text)
    episodes = {row.episode_uuid for row in unplaced if row.episode_uuid}
    elsewhere = fence.episodes_outside(episodes, set(key_epochs)) if episodes else set()
    return FailureTextClear(
        key_epochs, tuple(row for row in unplaced if row.episode_uuid not in elsewhere)
    )


__all__ = ["FailureTextClear", "plan_failure_text_clear", "with_failure_text_epoch"]
