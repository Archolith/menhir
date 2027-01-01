"""The one translation of an admission refusal, for writers of ADR 0028.

A context manager so the writer's own function still names ``execute_copy_fenced``, which the
text-writer lint requires.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from menhir.domain.erased_write import (
    ERASE_IN_PROGRESS_CODE,
    ErasedWriteRefusedError,
    erased_write_refusal,
)
from menhir.infrastructure.publish_fence import CopyFenced

__all__ = ["refusing_erased_promotion", "refusing_erased_writes"]


@contextmanager
def refusing_erased_writes() -> Iterator[None]:
    """Turn a fenced copy refused by an erase into its refusal; other fence failures pass on."""
    try:
        yield
    except CopyFenced as fenced:
        refusal = erased_write_refusal(fenced.reason)
        if refusal is None:
            raise
        raise refusal from None


@contextmanager
def refusing_erased_promotion() -> Iterator[None]:
    """:func:`refusing_erased_writes` for a write that makes a stored row recallable.

    A row still waiting for an erase to rewrite its text (``source_rederive_pending``) holds the
    old text, so it is refused as an unfinished erase rather than passed on.
    """
    try:
        with refusing_erased_writes():
            yield
    except CopyFenced as fenced:
        if fenced.reason != "source_rederive_pending":
            raise
        raise ErasedWriteRefusedError(ERASE_IN_PROGRESS_CODE, reason=fenced.reason) from None
