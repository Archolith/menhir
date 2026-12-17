"""Query-text privacy: redacted query references and withheld exception info.

The user's recall query text must never reach a log record or the recall audit trail,
not even inside an exception message or a rendered traceback. This module provides:

- :func:`query_ref`: a stable reference a log line can join to
  ``recall_query_log.query_sha256`` without revealing the text.
- :func:`withheld_exc_info`: an ``exc_info`` value that keeps the original stack frames
  while withholding every exception message in the chain.
"""

from __future__ import annotations

import hashlib
from types import TracebackType


class WithheldMessageError(Exception):
    """An exception whose text is only the chain of exception class names.

    It carries no ``__cause__``, ``__context__`` or notes from the original exception,
    so logging it cannot print the original messages.
    """


def query_ref(query: str | None) -> str:
    """Return a stable reference for a query text: ``sha256:<12 hex> len=<n>``.

    ``None`` is treated as ``""``. The text is encoded with ``errors="surrogatepass"`` so
    odd input (lone surrogates, for example) can never make this raise. The leading
    ``sha256:<12 hex>`` is a prefix of ``recall_query_log.query_sha256``, so an operator
    can join a log line to that table.
    """
    text = "" if query is None else query
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"sha256:{digest} len={len(text)}"


def _chain_names(exc: BaseException) -> list[str]:
    """Class names of ``exc`` then its cause/context chain, cycle-guarded.

    ``__cause__`` wins; otherwise ``__context__`` is chained when it is not suppressed.
    """
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.append(current.__class__.__name__)
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__context__ is not None and not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return names


def withheld_exc_info(
    exc: BaseException,
) -> tuple[type[BaseException], BaseException, TracebackType | None]:
    """Build an ``exc_info`` value that keeps the stack frames and withholds the message.

    The value is a fresh :class:`WithheldMessageError` whose text is only the chain of
    exception class names (the exception, then ``__cause__`` or ``__context__`` when it
    is not suppressed) joined by ``" <- "`` with a cycle guard. Its traceback is
    ``exc.__traceback__``. It carries no ``__cause__``, ``__context__`` or notes from
    the original, so logging it cannot print the original messages.
    """
    withheld = WithheldMessageError(" <- ".join(_chain_names(exc)))
    # Constructed inside an ``except`` block, the interpreter would attach the original
    # as ``__context__``; strip it (and cause/notes) so logging stays silent.
    withheld.__cause__ = None
    withheld.__context__ = None
    withheld.__traceback__ = exc.__traceback__
    return WithheldMessageError, withheld, exc.__traceback__
