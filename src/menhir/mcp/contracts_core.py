"""Shared JSON helpers, ToolScope, and tier helpers for the MCP contract modules.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, TypeVar
from menhir.tiers import TIER_RANK, tier_allows

logger = logging.getLogger("menhir.mcp.contracts")


_T = TypeVar("_T")


def _safe_precompute(label: str, name: str, fn: Callable[[], _T], fallback: _T) -> _T:
    """Evaluate a pre-runner computation (``call_payload``/``timeout_for``) defensively.

    Both run OUTSIDE ``track_mcp_call``'s try/except -- they are its own call
    arguments, evaluated before that function is even entered -- so an exception raised
    here used to skip ``_diagnose_failure``, telemetry recording, and the tool/resource's
    own ``error_mapper`` entirely and reach the bare FastMCP/MCP-SDK fallback, which under
    ``mask_error_details`` (or an exception whose ``str()`` is empty) surfaces as an
    undiagnosable generic JSON-RPC internal error. Logging the full traceback here keeps
    the diagnosis in server.log even though the caller falls back to *fallback* and the
    call proceeds through the normal, protected path.
    """
    try:
        return fn()
    except Exception:
        logger.exception("%s raised for `%s`; falling back to %r", label, name, fallback)
        return fallback


def _json_default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _as_fastmcp_tool_result(result: Any) -> Any:
    """A CallToolResult as standalone fastmcp's ToolResult, keeping isError (#669)."""
    from mcp.types import CallToolResult

    if not isinstance(result, CallToolResult):
        return result
    from fastmcp.tools.base import ToolResult

    return ToolResult(
        content=list(result.content),
        structured_content=result.structuredContent,
        meta=result.meta,
        is_error=bool(result.isError),
    )


def render_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, default=_json_default)


class ToolScope:
    """How a tool relates to tenant data, declared rather than inferred (CF-33).

    The namespace pin used to reach a tool only when `inspect.signature(self.endpoint)` happened
    to contain `namespace`. That is not a policy applied to callers; it is a policy applied to
    whichever endpoints happen to name a parameter. Adding a tool silently removed it from the
    pin's reach with no error and no log line, which is why this cluster has been patched
    per-site four times -- CF-16, CF-157, CF-64, CF-30 -- each correct, each leaving the next
    hole intact, and CF-30's own remediation finding a fifth inside the surface it had just fixed.

    Declaring the scope does not by itself close a hole. What it does is make an unconsidered
    tool a STARTUP FAILURE instead of a silent gap, and reduce "41 tools that are global by
    accident" to a list of roughly nine that a human can audit in a minute.
    """

    #: Takes a `namespace` argument; the pin is injected into it.
    NAMESPACED = "namespaced"
    #: Addressed by uuid. The pin cannot be injected as an argument, so tenancy must be checked
    #: at load -- the two-lookup pattern CF-64 established: refuse only when the object exists
    #: AND belongs to another silo, so genuinely-absent objects still report "not found".
    OBJECT = "object"
    #: Operational state that is genuinely not tenant-scoped (scheduler control, client admin).
    #: Kept deliberately small and reviewable.
    GLOBAL = "global"

    ALL = frozenset({NAMESPACED, OBJECT, GLOBAL})


_TIER_RANK = TIER_RANK


def _tier_allows(current: str, required: str) -> bool:
    """Return True when *current* tier satisfies the *required* tier."""
    return tier_allows(current, required)
