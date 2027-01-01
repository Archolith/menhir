"""MCP tool: build_context."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Annotated

from pydantic import Field

from menhir.domain.context_packing import (
    CONTEXT_DEFAULT_TOKENS,
    CONTEXT_MAX_PUBLIC_TOKENS,
    CONTEXT_MIN_PUBLIC_TOKENS,
)

from menhir.domain.recall import MAX_EXPLICIT_RECALL_RESULTS, InvalidQueryPresetError
from menhir.domain.temporal import InvalidTemporalCutoff, parse_iso8601
from menhir.mcp.service_access import get_mcp_session, get_request_session
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal

logger = logging.getLogger(__name__)


_PublicBudget = Annotated[int, Field(ge=CONTEXT_MIN_PUBLIC_TOKENS, le=CONTEXT_MAX_PUBLIC_TOKENS)]
_PublicLimit = Annotated[int | None, Field(ge=1, le=MAX_EXPLICIT_RECALL_RESULTS)]
_PublicCountedLimit = Annotated[int | None, Field(ge=0, le=50)]


def _build_temporal_header(effective_session_id: str) -> str | None:
    """Return a header only for the active, trusted session; never inspect another session."""
    session = get_request_session()
    if session is None or not session.session_id or session.session_id != effective_session_id:
        return None
    try:
        from menhir.mcp.telemetry import telemetry_store
        last_accessed = telemetry_store.get_session_last_accessed(session.session_id)
        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not last_accessed:
            return f"_{now_str} — first session_"
        last_dt = parse_iso8601(last_accessed)
        if last_dt is None:
            return None
        seconds = max(0.0, (now - last_dt).total_seconds())
        hours = seconds / 3600
        if hours < 1:
            elapsed = f"{int(seconds / 60)}m"
        elif hours < 48:
            elapsed = f"{hours:.1f}h"
        else:
            elapsed = f"{int(hours // 24)}d"
        return f"_{now_str} — {elapsed} since last session_"
    except Exception as exc:
        logger.debug("Could not build context temporal header (%s)", type(exc).__name__)
        return None


async def build_context(
    query: str,
    max_tokens: _PublicBudget = CONTEXT_DEFAULT_TOKENS,
    preset: str = "knowledge",
    session_id: str | None = None,
    include_scores: bool = False,
    namespace: str = "",
    include_warden_status: bool = False,
    limit: _PublicLimit = None,
    counted_verdict_limit: _PublicCountedLimit = None,
) -> str:
    """Build a token-budget-limited context string from recalled memories.

    Args:
        query: Natural language query to recall relevant memories.
        max_tokens: Token budget for the packed context (100–10,000; default 2000).
        preset: Recall preset — one of 'knowledge', 'recent', 'emotional', 'connected', or 'conflict' (default: 'knowledge').
        session_id: Optional session ID for session-scoped recall.
        include_scores: Include relevance scores in output (default: False).
        include_warden_status: Pack detailed Warden execution diagnostics into the budget (default false). Brief incomplete-check notices remain visible.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        limit: Optional. How many memories recall may return before packing (1-50). The token budget still applies. Omit for the default.
        counted_verdict_limit: Optional. Caps counted answers (0-50) so their places go to evidence. Omit for the default.
    """

    return await BuildContextTool().execute(
        query=query,
        max_tokens=max_tokens,
        preset=preset,
        session_id=session_id,
        include_scores=include_scores,
        include_warden_status=include_warden_status,
        namespace=namespace,
        limit=limit,
        counted_verdict_limit=counted_verdict_limit,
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
        max_tokens: _PublicBudget = CONTEXT_DEFAULT_TOKENS,
        preset: str = "knowledge",
        session_id: str | None = None,
        include_scores: bool = False,
        namespace: str = "",
        include_warden_status: bool = False,
        limit: _PublicLimit = None,
        counted_verdict_limit: _PublicCountedLimit = None,
    ) -> str:
        """Build a token-budget-limited context string from recalled memories.

        Args:
            query: Natural language query for memory recall.
            max_tokens: Token budget for the packed context (100–10,000; default 2000).
            preset: Recall preset, such as knowledge or recent.
            session_id: Optional session ID; defaults to the active session.
            include_scores: Include relevance scores in the packed context.
            namespace: Optional scope; an empty value keeps default behavior.
            include_warden_status: Include detailed Warden checks if they fit the budget.
            limit: Optional. How many memories recall may return before packing (1-50); the token budget still applies.
            counted_verdict_limit: Optional. Caps counted answers (0-50) so their places go to evidence.
        """
        if type(max_tokens) is not int or not CONTEXT_MIN_PUBLIC_TOKENS <= max_tokens <= CONTEXT_MAX_PUBLIC_TOKENS:
            raise McpToolRefusal("max_tokens must be an integer between 100 and 10000")
        if limit is not None and (
            type(limit) is not int or not 1 <= limit <= MAX_EXPLICIT_RECALL_RESULTS
        ):
            raise McpToolRefusal(
                f"limit must be an integer between 1 and {MAX_EXPLICIT_RECALL_RESULTS}"
            )
        if counted_verdict_limit is not None and (
            type(counted_verdict_limit) is not int or not 0 <= counted_verdict_limit <= 50
        ):
            raise McpToolRefusal("counted_verdict_limit must be an integer between 0 and 50")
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
                **({"limit": limit} if limit is not None else {}),
                **(
                    {"counted_verdict_limit": counted_verdict_limit}
                    if counted_verdict_limit is not None
                    else {}
                ),
            )
        except (InvalidQueryPresetError, InvalidTemporalCutoff) as exc:
            raise McpToolRefusal(str(exc)) from exc

        # Temporal header — client-id-specific last_accessed lookup
        temporal_header = await asyncio.to_thread(_build_temporal_header, effective_session_id)

        lines: list[str] = []
        if temporal_header:
            lines.append(temporal_header)
            lines.append("")
        from menhir.mcp.formatters import session_start_warning_lines

        warning_lines = await session_start_warning_lines(backend)
        if warning_lines:
            lines.extend(warning_lines)
            lines.append("")
        lines.append(str(result.get("context") or ""))
        lines.append("")
        lines.append("---")
        lines.append(
            f"Memories: {int(result.get('memory_count') or 0)} | "
            f"Tokens: ~{int(result.get('token_estimate') or 0)} ({result.get('estimation_mode') or 'unknown'})"
        )
        if bool(result.get("truncated")):
            lines.append("(truncated to fit budget)")
        from menhir.mcp.recall_query_log import log_recall_query

        await asyncio.to_thread(
            log_recall_query,
            self.operation,
            {
                "query": query,
                "preset": result.get("preset") or preset,
                "items": [{"uuid": uuid} for uuid in (result.get("memory_ids") or [])],
            },
            # The token budget always applies; a result count is logged only when the caller set one.
            {"namespace": namespace or None, **({"limit": limit} if limit is not None else {})},
        )
        return "\n".join(lines)
