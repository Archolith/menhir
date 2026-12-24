"""The one translation of an admission refusal, for writers of ADR 0028.

A context manager so the writer's own function still names ``execute_copy_fenced``, which the
text-writer lint requires.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from menhir.domain.erased_write import erased_write_refusal
from menhir.infrastructure.publish_fence import CopyFenced

__all__ = ["refusing_erased_writes"]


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
