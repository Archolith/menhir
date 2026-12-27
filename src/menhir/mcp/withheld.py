"""Withheld-memory fields shared by detail resources and the provenance tool."""

from __future__ import annotations

_WITHHELD_MESSAGES = {
    "erase_in_progress": "This memory's text is withheld while an erase is unfinished in its namespace.",
    "erased": "This memory's text is withheld because the memory was erased or is being erased.",
}
_FALLBACK_MESSAGE = "This memory's text is withheld."


def withheld_fields(reason: str | None) -> dict[str, str]:
    """The `withheld` reason and message for a withheld row, or an empty dict."""
    if not reason:
        return {}
    return {
        "withheld": reason,
        "withheld_message": _WITHHELD_MESSAGES.get(reason, _FALLBACK_MESSAGE),
    }
