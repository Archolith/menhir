"""MCP tool: build_context."""

from __future__ import annotations

from datetime import datetime, timezone

from menhir.domain.recall import InvalidQueryPresetError
from menhir.mcp.service_access import get_mcp_session, get_request_session
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal


def _build_temporal_header() -> str | None:
    """Return a temporal context line for the current caller, or None.

    Keyed by session_id so each conversation/window has independent tracking.
    """
    session = get_request_session()
    if session is None or not session.session_id:
        return None
    try:
        from menhir.mcp.telemetry import telemetry_store
        last_accessed = telemetry_store.get_session_last_accessed(session.session_id)
        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not last_accessed:
            return f"_{now_str} — first session_"
        last_dt = datetime.fromisoformat(last_accessed)
        delta = now - last_dt
        hours = delta.total_seconds() / 3600
        if hours < 1:
            elapsed = f"{int(delta.total_seconds() / 60)}m"
        elif hours < 48:
            elapsed = f"{hours:.1f}h"
        else:
            elapsed = f"{delta.days}d"
        return f"_{now_str} — {elapsed} since last session_"
    except Exception:
        return None


async def build_context(
    query: str,
    max_tokens: int = 2000,
    preset: str = "knowledge",
    session_id: str | None = None,
    include_scores: bool = False,
    namespace: str = "",
    include_warden_status: bool = False,
) -> str:
    """Build a token-budget-limited context string from recalled memories.

    Args:
        query: Natural language query to recall relevant memories.
        max_tokens: Token budget for the returned context (default: 2000).
        preset: Recall preset — one of 'knowledge', 'recent', 'emotional', 'connected', or 'conflict' (default: 'knowledge').
        session_id: Optional session ID for session-scoped recall. Use the ID supplied by the prompt hook to share noticing alerts.
        include_scores: Include relevance scores in output (default: False).
        include_warden_status: Pack detailed Warden execution diagnostics into the budget (default false). Brief incomplete-check notices remain visible.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
    """

    return await BuildContextTool().execute(
        query=query,
        max_tokens=max_tokens,
        preset=preset,
        session_id=session_id,
        include_scores=include_scores,
        include_warden_status=include_warden_status,
        namespace=namespace,
    )


class BuildContextTool(BaseTextTool):
    name = "build_context"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Build Context"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "Build a token-budget-limited context string."

    async def endpoint(
        self,
        query: str,
        max_tokens: int = 2000,
        preset: str = "knowledge",
        session_id: str | None = None,
        include_scores: bool = False,
        namespace: str = "",
        include_warden_status: bool = False,
    ) -> str:
        """Build a token-budget-limited context string from recalled memories."""
        backend = self.get_backend()
        effective_session_id = session_id or get_mcp_session().session_id
        try:
            result = await backend.build_context(
                query,
                max_tokens=max_tokens,
                preset=preset,
                session_id=effective_session_id,
                include_scores=include_scores,
                **({"include_warden_status": True} if include_warden_status else {}),
                namespace=namespace or None,
            )
        except InvalidQueryPresetError as exc:
            raise McpToolRefusal(str(exc)) from exc

        # Temporal header — client-id-specific last_accessed lookup
        temporal_header = _build_temporal_header()

        lines: list[str] = []
        if temporal_header:
            lines.append(temporal_header)
            lines.append("")
        from menhir.mcp.formatters import session_start_warning_lines

        warning_lines = await session_start_warning_lines(backend)
        if warning_lines:
            lines.extend(warning_lines)
            lines.append("")
        tail: list[str] = [str(result.get("context") or ""), "", "---"]
        tail.append(
            f"Memories: {int(result.get('memory_count') or 0)} | "
            f"Tokens: ~{int(result.get('token_estimate') or 0)} ({result.get('estimation_mode') or 'unknown'})"
        )
        if bool(result.get("truncated")):
            tail.append("(truncated to fit budget)")
        from menhir.mcp.feedback import recall_receipt_footer

        footer = recall_receipt_footer(self.operation)
        if footer:
            tail.append(footer)

        # Noticing delivery runs last and entirely fail-open: nothing after a claim can raise.
        noticing_lines: list[str] = []
        try:
            from menhir.config import MemorySettings
            from menhir.mcp.contracts import get_pinned_namespace
            from menhir.services.noticing_delivery import (
                DeliveryContext,
                deliver_contextual_alert_lines_async,
                resolve_delivery_session_id,
            )

            noticing_lines = await deliver_contextual_alert_lines_async(
                DeliveryContext(
                    session_id=resolve_delivery_session_id(session_id),
                    surface="build_context",
                    namespace=namespace,
                    caller_pinned_namespace=get_pinned_namespace(),
                    query=query,
                ),
                noticing_enabled=MemorySettings.from_env().noticing_enabled,
            )
        except Exception:
            noticing_lines = []
        if noticing_lines:
            lines.extend(noticing_lines)
            lines.append("")
        lines.extend(tail)
        return "\n".join(lines)
