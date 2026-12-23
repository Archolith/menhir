"""Shared MCP contract classes for tools and resources."""

from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Mapping
from functools import wraps
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar

from menhir.core.backend_protocol import MemoryBackend
from menhir.core.request_context import get_request_tool_allowlist
from menhir.infrastructure.telemetry import record_destructive_op, record_mcp_event
from menhir.mcp.service_access import (
    build_memory_backend,
    get_client_tool_allowlist,
    get_pinned_namespace,
    oauth_tool_scope_denial,
    get_request_session,
    get_request_tier,
    request_uses_query_auth,
    require_trusted_client_identity,
)
from menhir.mcp.telemetry import track_mcp_call
from menhir.mcp.telemetry.tracker import McpToolAccessDenied, McpToolRefusal
from menhir.tiers import TIER_RANK, tier_allows

if TYPE_CHECKING:
    from fastmcp import FastMCP

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.mcp.contracts.
from menhir.mcp.contracts_core import (
    logger, _T, _TIER_RANK, _safe_precompute, _json_default, _as_fastmcp_tool_result, render_json, ToolScope, _tier_allows,
)
from menhir.mcp.contracts_query_auth import (
    _QUERY_AUTH_ALLOWED_TOOLS_CACHE, QUERY_AUTH_ALLOWED_TOOLS, QUERY_AUTH_ADD_MEMORY_LIMIT, QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS, _QUERY_AUTH_SWEEP_BUDGET, _query_add_memory_events, _query_add_memory_lock, _query_add_memory_sweep_cursor, _compute_query_auth_allowed_tools, _QueryAuthAllowlistProxy, _query_auth_rate_limit_key, _sweep_query_add_memory_keys, _consume_query_add_memory_budget, _try_log_query_auth_usage, _try_record_destructive_op_mcp, register_query_auth_tools,
)
from menhir.mcp.contracts_scope import (
    _declares_object_key, assert_tool_scopes_declared, tool_allowed_for_request, resource_listed_for_request,
)
from menhir.mcp.contracts_resource import BaseJsonResource
from menhir.mcp.contracts_metadata import (
    _TIER_OAUTH_SCOPES, _SAFETY_HINT_FIELDS, validate_tool_metadata,
)
from menhir.mcp.contracts_tool import BaseTool, BaseTextTool, BaseJsonTool

__all__ = [
    'logger',
    '_T',
    '_safe_precompute',
    '_json_default',
    '_as_fastmcp_tool_result',
    'render_json',
    '_QUERY_AUTH_ALLOWED_TOOLS_CACHE',
    '_compute_query_auth_allowed_tools',
    '_QueryAuthAllowlistProxy',
    'QUERY_AUTH_ADD_MEMORY_LIMIT',
    'QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS',
    'QUERY_AUTH_ALLOWED_TOOLS',
    'register_query_auth_tools',
    '_QUERY_AUTH_SWEEP_BUDGET',
    '_query_add_memory_events',
    '_query_add_memory_lock',
    '_query_add_memory_sweep_cursor',
    '_query_auth_rate_limit_key',
    '_sweep_query_add_memory_keys',
    '_consume_query_add_memory_budget',
    'ToolScope',
    '_TIER_RANK',
    '_tier_allows',
    '_try_log_query_auth_usage',
    '_try_record_destructive_op_mcp',
    '_declares_object_key',
    'assert_tool_scopes_declared',
    'tool_allowed_for_request',
    'resource_listed_for_request',
    'BaseJsonResource',
    '_TIER_OAUTH_SCOPES',
    '_SAFETY_HINT_FIELDS',
    'validate_tool_metadata',
    'BaseTool',
    'BaseTextTool',
    'BaseJsonTool',
    'annotations',
    'inspect',
    'json',
    'logging',
    'threading',
    'time',
    'ABC',
    'abstractmethod',
    'deque',
    'Mapping',
    'wraps',
    'TYPE_CHECKING',
    'Any',
    'Awaitable',
    'Callable',
    'TypeVar',
    'MemoryBackend',
    'get_request_tool_allowlist',
    'record_destructive_op',
    'record_mcp_event',
    'build_memory_backend',
    'get_client_tool_allowlist',
    'get_pinned_namespace',
    'oauth_tool_scope_denial',
    'get_request_session',
    'get_request_tier',
    'request_uses_query_auth',
    'require_trusted_client_identity',
    'track_mcp_call',
    'McpToolAccessDenied',
    'McpToolRefusal',
    'TIER_RANK',
    'tier_allows',
    'FastMCP',
]
