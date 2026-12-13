"""Shared constants for the scheduler-task modules.

Part of menhir.services.scheduler_tasks; re-exported by that facade.
"""

from __future__ import annotations

import logging
from menhir.infrastructure.memory_queries import STALE_PENDING_CONFLICT_SECONDS

logger = logging.getLogger("menhir.services.scheduler_tasks")


_NEVER_RETRIED_CLASSIFICATIONS = ("terminal", "manual_review")


_PENDING_CONFLICT_WARN_S = STALE_PENDING_CONFLICT_SECONDS
