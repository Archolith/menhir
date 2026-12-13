"""Shared logger and timeout constants for the runtime modules.

Part of menhir.core.runtime; re-exported by that facade.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("menhir.core.runtime")


INIT_TIMEOUT = 30


SAGA_GATE_WAIT_SECONDS = 300.0


_SAGA_GATE_POLL_SECONDS = 2.0
