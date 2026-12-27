"""Re-ingesting a document or project scan after an erase (ADR 0028, "re-ingest").

Both callers key their episode on a hash of the content, so a deliberate re-ingest after an erase
would be refused forever. Running the ingest again is a new decision, not a retry: it is stored
under a derived key. The derivation is fixed (no random or time-based part), so a re-run after a
timeout reaches the same live key and replays it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from menhir.domain.erased_write import ERASE_IN_PROGRESS_CODE, ErasedWriteRefusedError

#: How many derived keys are tried after the base key.
REINGEST_KEY_LIMIT = 20

_T = TypeVar("_T")


async def queue_under_reingest_key(queue: Callable[[str], Awaitable[_T]], base_key: str) -> _T:
    """``queue(key)`` under the first of ``base_key``, ``base_key:r1`` ... that was not erased.

    Only ``retry_key_erased`` moves to the next key. Every other refusal and error passes through,
    as does the last key's refusal. The caller's timeout covers the whole walk.
    """
    key = base_key
    for generation in range(1, REINGEST_KEY_LIMIT + 1):
        try:
            return await queue(key)
        except ErasedWriteRefusedError as exc:
            if exc.reason != "retry_key_erased":
                raise
        key = f"{base_key}:r{generation}"
    return await queue(key)


def reingest_refusal_detail(exc: ErasedWriteRefusedError, *, rerun: str) -> str:
    """Why the text was not stored, for an ingest caller. ``rerun`` says how to try again.

    Built from the code and reason only, so it reads the same in local and HTTP mode.
    """
    if exc.code == ERASE_IN_PROGRESS_CODE:
        why = f"an erase is in progress. Try again later{rerun}"
    elif exc.reason == "retry_key_erased":
        why = (
            "it was erased, and it has been re-ingested and erased as often as is allowed "
            "after an erase. Do not retry"
        )
    else:
        why = "the content was erased and it must not be retried"
    return f"its text was not stored as a memory: {why}"


__all__ = ["REINGEST_KEY_LIMIT", "queue_under_reingest_key", "reingest_refusal_detail"]
