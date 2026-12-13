"""Shared router and constants for the API route modules.

Part of menhir.api.routes; re-exported by that facade.
"""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends
from .route_tools import enforce_route_tool_allowlist
from .scrub_route import ScrubbingAPIRoute

logger = logging.getLogger("menhir.api.routes")


router = APIRouter(
    prefix="/api",
    route_class=ScrubbingAPIRoute,
    dependencies=[Depends(enforce_route_tool_allowlist)],
)


_INTERNAL_BACKEND_PREFIX = "/internal/backend"
