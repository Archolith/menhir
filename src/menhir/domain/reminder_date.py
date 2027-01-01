"""The one accepted spelling of the day a reminder is due."""

from __future__ import annotations

from datetime import date


def normalize_reminder_date(value: object, *, field: str) -> str:
    """Return ``value`` as ``YYYY-MM-DD``, or raise ValueError naming ``field``.

    Graph readers compare reminder days as text, so only this spelling may be stored. A value with a
    time is refused, not cut to its day: the day it means depends on a time zone nobody gave.
    """
    try:
        if not isinstance(value, str):
            raise TypeError("not text")
        return date.fromisoformat(value.strip()).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD), got {value!r}") from exc


def normalize_due_date(value: object) -> str | None:
    """A to-do's optional ``due_date``: None when absent or blank, else a canonical day."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return normalize_reminder_date(value, field="due_date")
