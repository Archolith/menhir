"""The survivor's erase epoch, as merge and merge undo store it in their request (ADR 0028 step 3).

A saga reads the epoch before it reads any text, and its graph write is admitted only at that epoch.
A replay uses the stored value, never a fresh one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

#: Request key of the epoch read before the operation's text was read.
EPOCH_KEY = "erasure_epoch"

#: Fixed ``last_error`` of a row closed unapplied because an erase may have run since PREPARE.
ERASED_SINCE_PREPARE = "an erase may have run since PREPARE; not applied"

#: Start of the ``last_error`` of a row the erase fence refused; the reason follows in brackets.
REFUSED_BY_FENCE = "the erase fence refused the write; not applied"


class _EpochReader(Protocol):
    def read_merge_copy_epoch(self, survivor_uuid: str) -> int | None: ...


def stored_epoch(request: Mapping[str, object]) -> int | None:
    """The request's epoch; None when it is missing or not an int."""
    value = request.get(EPOCH_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def epoch_moved(
    adapter: _EpochReader, request: Mapping[str, object], survivor_uuid: str
) -> bool:
    """Whether the survivor's epoch is no longer the stored one.

    False when the survivor is gone: there is no epoch to compare, and the caller's state checks
    decide that case.
    """
    current = adapter.read_merge_copy_epoch(survivor_uuid)
    if current is None:
        return False
    return stored_epoch(request) != current
