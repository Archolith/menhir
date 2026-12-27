"""The refusal a caller gets when a write would bring back erased text (ADR 0028 decision 4).

Not a ``ValueError``: that would read as a bad request (400). The messages are fixed text and name
no key, id or caller text.
"""

from __future__ import annotations

#: Stable wire codes. ``erased`` must not be retried; ``erase_in_progress`` may be.
ERASED_CODE = "erased"
ERASE_IN_PROGRESS_CODE = "erase_in_progress"

_MESSAGES = {
    ERASED_CODE: "this write was not stored: the content was erased and it must not be retried",
    ERASE_IN_PROGRESS_CODE: "this write was not stored: an erase is in progress, try again later",
}

#: Refusal reason -> code. Explicit on purpose: ``source_marked`` counts as transient for queue
#: claims, but a write refused for it would be retried forever.
_CODES = {
    "retry_key_erased": ERASED_CODE,
    "source_marked": ERASED_CODE,
    "erasing_ops": ERASE_IN_PROGRESS_CODE,
}


class ErasedWriteRefusedError(Exception):
    """A write was refused because of an erase. Nothing was written."""

    def __init__(self, code: str, *, reason: str = "") -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.reason = reason
        self.permanent = code == ERASED_CODE


def erased_write_refusal(reason: str) -> ErasedWriteRefusedError | None:
    """The refusal for an admission ``reason``, or None when the reason is not an erase answer."""
    code = _CODES.get(reason)
    return None if code is None else ErasedWriteRefusedError(code, reason=reason)


def erased_write_refusal_from_code(code: object, reason: object) -> ErasedWriteRefusedError | None:
    """Rebuild a refusal from a response body; None for any other code."""
    if code not in _MESSAGES:
        return None
    return ErasedWriteRefusedError(str(code), reason=reason if isinstance(reason, str) else "")
