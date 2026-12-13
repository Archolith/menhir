"""Backend Protocol for menhir MCP tool/resource abstraction.

This Protocol defines the interface that both RuntimeProvider (in-process)
and BackendClient (HTTP-backed) must implement. MCP tools and resources
call methods on this interface instead of reaching into BuildArtifacts
or lifecycle._state directly.

Design principles:
- Grouped by domain, not by internal service decomposition
- All methods are async (HTTP-backed impl needs it; in-process can await trivially)
- No callbacks in signatures (HTTP can't serialize them; tools handle progress locally)
- Return types are serializable (dict, list, str, bool, int, None)
- Session is passed explicitly where needed, never inherited from process state

Implementation notes for RuntimeProvider:
- Domain objects (RecallResult, QueueResult, ContextResult, RecoveryResult) must be
  converted to dicts via .model_dump() or equivalent before returning.
- Enum parameters (preset, states) arrive as strings; convert to enum before
  calling the underlying service (e.g., QueryPreset(preset)).
- ProjectScanResult must be serialized by the caller before passing to
  write_project_structure(); RuntimeProvider can reconstruct if needed.
- recover_orphans on_progress callback is RuntimeProvider-only; Protocol
  returns the final result dict.

Implementation notes for BackendClient:
- All methods map to HTTP endpoints on the menhir serve API.
- Timeout/retry semantics may differ from in-process calls; the BackendClient
  implementation should document its defaults.

Usage (after Phase 3 migration):
    class SomeTool(BaseTool):
        async def endpoint(self, ...) -> str:
            backend = self.get_backend()  # returns MemoryBackend
            result = await backend.recall(query, preset="knowledge", limit=10)
            ...
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

# Compatibility re-exports: existing callers and tests import these names
# from menhir.core.backend_protocol.
from menhir.core.backend_protocol_ingest import IngestBackend
from menhir.core.backend_protocol_recall import RecallBackend
from menhir.core.backend_protocol_structure import StructureBackend
from menhir.core.backend_protocol_ops import OperationsBackend
from menhir.core.backend_protocol_telemetry import TelemetryBackend
from menhir.core.backend_protocol_todos import TodoBackend
from menhir.core.backend_protocol_temporal import TemporalBackend


@runtime_checkable
class MemoryBackend(
    IngestBackend,
    RecallBackend,
    StructureBackend,
    OperationsBackend,
    TelemetryBackend,
    TodoBackend,
    TemporalBackend,
    Protocol,
):
    """Unified interface for all MCP tool/resource service access."""


__all__ = [
    'MemoryBackend',
    'IngestBackend',
    'RecallBackend',
    'StructureBackend',
    'OperationsBackend',
    'TelemetryBackend',
    'TodoBackend',
    'TemporalBackend',
    'annotations',
    'Any',
    'Protocol',
    'runtime_checkable',
]
