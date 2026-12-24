"""SQLite telemetry store and recorders — infrastructure layer.

Services, infrastructure, and MCP code all import telemetry from here.
The ``mcp.telemetry`` package re-exports these symbols alongside the
MCP-specific ``track_mcp_call`` helper so existing imports keep working.
"""

from .recorders import (
    current_traceback_text,
    record_destructive_op,
    record_episode_task_event,
    record_failure_event,
    record_lifecycle_action,
    record_lifecycle_event,
    read_merge_audit_watermark,
    record_llm_usage_event,
    record_mcp_event,
    record_memory_revision,
    record_memory_revision_unless_erased,
    record_merge,
)
from .task_ids import build_episode_task_id
from .store import (
    McpTelemetryStore,
    connect_telemetry_db,
    default_telemetry_db_path,
    telemetry_store,
)


def enable_llm_usage_telemetry() -> None:
    """Route non-episode LLM calls into the process telemetry sidecar."""

    from menhir.infrastructure.observability import set_default_llm_usage_callback

    set_default_llm_usage_callback(lambda event: record_llm_usage_event(event=event))


def enable_operator_warning_persistence() -> None:
    """Persist provider auth/billing failures so they survive restarts and can be acknowledged."""

    from menhir.infrastructure.observability import set_provider_warning_sink
    from menhir.infrastructure.telemetry.operator_warnings_store import OperatorWarningSink

    set_provider_warning_sink(OperatorWarningSink())

__all__ = [
    "build_episode_task_id",
    "McpTelemetryStore",
    "connect_telemetry_db",
    "default_telemetry_db_path",
    "telemetry_store",
    "current_traceback_text",
    "record_destructive_op",
    "record_episode_task_event",
    "record_failure_event",
    "record_lifecycle_action",
    "record_lifecycle_event",
    "record_llm_usage_event",
    "record_mcp_event",
    "record_memory_revision",
    "record_memory_revision_unless_erased",
    "read_merge_audit_watermark",
    "record_merge",
    "enable_llm_usage_telemetry",
    "enable_operator_warning_persistence",
]
