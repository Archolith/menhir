"""Shared runtime lifecycle — canonical runtime owner for stdio and HTTP."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial
from time import perf_counter
from typing import Any

from menhir.config import MemorySettings
from menhir.core import build_memory_services, prepare_memory_runtime
from menhir.core.bootstrap import build_graph_adapter
from menhir.core.runtime_preflight import collect_runtime_capabilities
from menhir.domain import new_session
from menhir.extensions import RuntimeExtensions, resolve_graph_extensions
from menhir.infrastructure.graph_backend import runtime_graph_backend
from menhir.infrastructure.telemetry import (
    enable_llm_usage_telemetry,
    enable_operator_warning_persistence,
    record_lifecycle_event,
)
from menhir.infrastructure.view_embedder import make_view_embedder, view_embedder_version
from menhir.services import MaintenanceScheduler
from menhir.services.embedding_identity import embedder_model_name

from .runtime_support import (
    RuntimeContext,
    RuntimeState,  # noqa: F401 - MCP lifecycle compatibility re-export
    _annotate_runtime_failures,
    _has_recent_flagged_bootstrap_read,  # noqa: F401 - lifecycle compatibility re-export
    _init_lock,
    _remember_flagged_bootstrap_read,  # noqa: F401 - lifecycle compatibility re-export
    _state,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.core.runtime.
from menhir.core.runtime_core import (
    logger, INIT_TIMEOUT, SAGA_GATE_WAIT_SECONDS, _SAGA_GATE_POLL_SECONDS,
)
from menhir.core.runtime_startup import _run_initial_structure_scan, _run_startup_artifact_reconcile
from menhir.core.runtime_saga import (
    _saga_admission_refusal, _build_saga_dispatcher, _observe_saga_backlog, SagaRecoveryNotWriteReady, _refuse_saga_write_admission, _saga_write_admission_refused, _recover_saga_backlog, _run_startup_saga_observe, _run_startup_saga_recovery, _run_startup_saga_recovery_inner, _record_projection_report, _saga_recovery_is_armed,
)
from menhir.core.runtime_scheduler import (
    _start_scheduler, _stop_scheduler, _run_orphan_recovery_in_background,
)
from menhir.core.runtime_shutdown import (
    _clear_runtime_state, _cleanup_built_artifacts, _shutdown_runtime, _schedule_shutdown_runtime, _shutdown_runtime_sync,
)
from menhir.core.runtime_init import (
    _initialize_services, _get_services, _bootstrap_runtime_on_startup, mcp_lifespan, start_runtime, stop_runtime,
)

__all__ = [
    'logger',
    'INIT_TIMEOUT',
    '_run_initial_structure_scan',
    '_run_startup_artifact_reconcile',
    '_build_saga_dispatcher',
    '_observe_saga_backlog',
    'SagaRecoveryNotWriteReady',
    '_saga_admission_refusal',
    '_refuse_saga_write_admission',
    '_saga_write_admission_refused',
    'SAGA_GATE_WAIT_SECONDS',
    '_SAGA_GATE_POLL_SECONDS',
    '_recover_saga_backlog',
    '_run_startup_saga_observe',
    '_run_startup_saga_recovery',
    '_run_startup_saga_recovery_inner',
    '_record_projection_report',
    '_start_scheduler',
    '_stop_scheduler',
    '_run_orphan_recovery_in_background',
    '_clear_runtime_state',
    '_cleanup_built_artifacts',
    '_shutdown_runtime',
    '_schedule_shutdown_runtime',
    '_shutdown_runtime_sync',
    '_initialize_services',
    '_get_services',
    '_bootstrap_runtime_on_startup',
    '_saga_recovery_is_armed',
    'mcp_lifespan',
    'start_runtime',
    'stop_runtime',
    'annotations',
    'asyncio',
    'logging',
    'socket',
    'AsyncIterator',
    'asynccontextmanager',
    'suppress',
    'partial',
    'perf_counter',
    'Any',
    'MemorySettings',
    'build_memory_services',
    'prepare_memory_runtime',
    'build_graph_adapter',
    'collect_runtime_capabilities',
    'new_session',
    'RuntimeExtensions',
    'resolve_graph_extensions',
    'runtime_graph_backend',
    'enable_llm_usage_telemetry',
    'enable_operator_warning_persistence',
    'record_lifecycle_event',
    'make_view_embedder',
    'view_embedder_version',
    'MaintenanceScheduler',
    'embedder_model_name',
    'RuntimeContext',
    'RuntimeState',
    '_annotate_runtime_failures',
    '_has_recent_flagged_bootstrap_read',
    '_init_lock',
    '_remember_flagged_bootstrap_read',
    '_state',
]
