"""MCP tool: get_noticing_status (P3)."""

from __future__ import annotations

import asyncio

from menhir.mcp.contracts import ToolScope, get_pinned_namespace
from menhir.mcp.tools.base import BaseTextTool
from menhir.services.noticing_status import (
    format_noticing_status,
    get_noticing_status_sync,
)


async def get_noticing_status(subject_prefix: str = "", namespace: str = "") -> str:
    """Return current noticing baselines, open alarms, and recently cleared notices.

    Args:
        subject_prefix: Optional subject prefix filter (e.g. ``ci/``, ``test/``, ``tool/``).
        namespace: Optional namespace filter. Pinned clients are restricted to their own
            namespace and never see deployment-wide (``_deployment``) rows.
    """
    return await GetNoticingStatusTool().execute(subject_prefix=subject_prefix, namespace=namespace)


class GetNoticingStatusTool(BaseTextTool):
    name = "get_noticing_status"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Get Noticing Status"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = (
        "Return current noticing baselines, open alarms, and recently cleared notices "
        "(read-only; deployment-wide rows are hidden from pinned callers)."
    )

    async def endpoint(self, subject_prefix: str = "", namespace: str = "") -> str:
        from menhir.core.runtime import _state

        built = _state.built
        if built is None:
            # Out-of-process (stdio with MENHIR_BACKEND_URL): the sidecar belongs to the server, so
            # do not read a local DB or local env flag.
            return "Noticing status is unavailable here: no in-process runtime (backend-client mode)."
        settings = getattr(built, "settings", None)
        pinned = get_pinned_namespace()
        status = await asyncio.to_thread(
            get_noticing_status_sync,
            subject_prefix=subject_prefix,
            namespace=namespace,
            caller_pinned_namespace=pinned,
            noticing_enabled=bool(getattr(settings, "noticing_enabled", False)),
        )
        return format_noticing_status(status)
