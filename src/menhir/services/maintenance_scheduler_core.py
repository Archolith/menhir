"""Shared constants and helpers for the maintenance scheduler modules.

Part of menhir.services.maintenance_scheduler; re-exported by that facade.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger("menhir.services.maintenance_scheduler")


_PROJECTION_BATCH_SIZE = 100


_PROJECTION_INTERVAL_S = 30.0


_RETAINED_SLICE_S = 10.0


_RETAINED_INTERVAL_S = 5.0


class _LeaseLostDuringJob(Exception):
    """Raised when a job is abandoned because lease ownership stopped being provable.

    Distinct from a job failure: nothing went wrong with the work, this process simply lost
    the right to be doing it (CF-100).
    """

    def __init__(self, operation: str) -> None:
        super().__init__(
            f"maintenance job `{operation}` abandoned: scheduler lease ownership is no longer provable"
        )
        self.operation = operation


@dataclass
class _JobState:
    interval_s: float
    last_started_at: str | None = None
    last_completed_at: str | None = None
    last_duration_ms: int | None = None
    last_success: bool | None = None
    last_result: dict[str, object] | None = None
    runs: int = 0
    # A one-shot job that has finished: never due again; its last result stays in status.
    retired: bool = False
