"""The error `menhir up` raises when it cannot continue safely (kept apart so helpers can import it)."""

from __future__ import annotations


class UpError(RuntimeError):
    """Raised when `menhir up` cannot continue safely."""
