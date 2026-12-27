"""Small memory-aware Neo4j explorer."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.responses import JSONResponse as _BaseJSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

import menhir
from menhir.config import MemorySettings
from menhir.config.settings import is_loopback_host
from menhir.extensions import RuntimeExtensions
from menhir.explorer.feature_taxonomy import classify, parent_order
from menhir.explorer.recall_lab import (
    DEFAULT_ARMS,
    RecallLabRequest,
    redact_recall_lab_history_row,
    redact_recall_lab_request,
    run_recall_lab,
)
from menhir.explorer.recall_packet_prototype import (
    QUERY_FILTERED_PACKET_VERSION,
    build_query_filtered_recall_packet,
)
from menhir.explorer.extraction_lab import (
    ExtractionLabRequest,
    redact_extraction_lab_history_row,
    run_extraction_lab,
)
from menhir.explorer.bench_runs import BenchRunCatalog, BenchRunTaskReader, CONTRACT_VERSION, _outcome_counts, _filtered_task_ids, _nav_neighbors, _normalize_outcome, _outcome_from_primary
from menhir.privacy import redact_mapping, redact_rows
from menhir.infrastructure.graph_backend import GraphBackend, build_graph_backend, open_graph_store, release_graph_store
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.mcp.telemetry import telemetry_store

# Usage-dashboard time windows -> lookback hours (None = all-time history).

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.explorer.app.
from menhir.explorer.explorer_app_core import (
    FEATURE_WINDOWS, TEMPLATES, STATIC_DIR, QueryFilteredPacketRequest, _scrub_or_withhold, JSONResponse, _ScrubbingTemplates,
)
from menhir.explorer.explorer_app_helpers import (
    _settings_from_env, _repo_from_settings, _scope_badge, _node_kind, _graph_node_class, _explorer_backend, _recent_episodes, _queued_episodes, _failed_episodes, _recovered_episodes, _successful_episodes, _recent_sessions, _flagged_nodes, _candidates, _search_entities, _node_detail, _session_detail, _graph_elements, _session_graph_elements, _feature_report, _reveal, _redact_detail, _redact_session, _redact_graph_elements, _runtime_recall_service, _runtime_llm, _recall_lab_store, _extraction_lab_store, _require_explorer_readonly, _require_explorer_agent, _request_graph_backend,
)
from menhir.explorer.explorer_app_router import create_explorer_router

__all__ = [
    'FEATURE_WINDOWS',
    'QueryFilteredPacketRequest',
    '_scrub_or_withhold',
    'JSONResponse',
    '_ScrubbingTemplates',
    'TEMPLATES',
    'STATIC_DIR',
    '_settings_from_env',
    '_repo_from_settings',
    '_scope_badge',
    '_node_kind',
    '_graph_node_class',
    '_explorer_backend',
    '_recent_episodes',
    '_queued_episodes',
    '_failed_episodes',
    '_recovered_episodes',
    '_successful_episodes',
    '_recent_sessions',
    '_flagged_nodes',
    '_candidates',
    '_search_entities',
    '_node_detail',
    '_session_detail',
    '_graph_elements',
    '_session_graph_elements',
    '_feature_report',
    '_reveal',
    '_redact_detail',
    '_redact_session',
    '_redact_graph_elements',
    '_runtime_recall_service',
    '_runtime_llm',
    '_recall_lab_store',
    '_extraction_lab_store',
    '_require_explorer_readonly',
    '_require_explorer_agent',
    '_request_graph_backend',
    'create_explorer_router',
    'create_app',
    'annotations',
    'asyncio',
    'os',
    'asynccontextmanager',
    'Path',
    'Any',
    'load_dotenv',
    'FastAPI',
    'HTTPException',
    'Query',
    'Request',
    'HTMLResponse',
    'RedirectResponse',
    '_BaseJSONResponse',
    'StaticFiles',
    'Jinja2Templates',
    'BaseModel',
    'ConfigDict',
    'Field',
    'menhir',
    'MemorySettings',
    'is_loopback_host',
    'RuntimeExtensions',
    'classify',
    'parent_order',
    'DEFAULT_ARMS',
    'RecallLabRequest',
    'redact_recall_lab_history_row',
    'redact_recall_lab_request',
    'run_recall_lab',
    'QUERY_FILTERED_PACKET_VERSION',
    'build_query_filtered_recall_packet',
    'ExtractionLabRequest',
    'redact_extraction_lab_history_row',
    'run_extraction_lab',
    'BenchRunCatalog',
    'BenchRunTaskReader',
    'CONTRACT_VERSION',
    '_outcome_counts',
    '_filtered_task_ids',
    '_nav_neighbors',
    '_normalize_outcome',
    '_outcome_from_primary',
    'redact_mapping',
    'redact_rows',
    'GraphBackend',
    'build_graph_backend',
    'open_graph_store',
    'PendingActionStore',
    'telemetry_store',
]


def create_app(
    *,
    settings: MemorySettings | None = None,
    repo: Any = None,
    recall_service: object | None = None,
    llm: object | None = None,
    recall_lab_store: object | None = None,
    extraction_lab_store: object | None = None,
    bench_run_catalog: BenchRunCatalog | None = None,
    extensions: RuntimeExtensions | None = None,
) -> FastAPI:
    settings = settings or _settings_from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from menhir.core.bootstrap import build_graph_adapter, resolve_graph_extensions

        registry = resolve_graph_extensions(extensions)
        owned_repo = repo is None
        store = repo or _repo_from_settings(settings)
        try:
            app.state.settings = settings
            app.state.graph_backend = (
                store if isinstance(store, GraphBackend) else build_graph_backend(store)
            )
            app.state.recall_service = recall_service
            app.state.llm = llm
            app.state.recall_lab_store = recall_lab_store
            app.state.extraction_lab_store = extraction_lab_store
            app.state.bench_run_catalog = bench_run_catalog
            app.state.owned_repo = owned_repo
            # SSOT-05: route candidate approval/rejection through the same canonical,
            # contradiction-checked CandidateService the backend/MCP path uses, instead
            # of Explorer's own local Cypher writers. Explorer has no live Graphiti/LLM
            # client by design (it's a small, mostly-read UI) -- UnavailableGraphitiClient
            # makes the contradiction check a safe no-op (LifecycleService and
            # CandidateService both already treat it as best-effort), so approval still
            # gets the same promotion/consistency guarantees even without live search.
            from menhir.core.bootstrap import UnavailableGraphitiClient
            from menhir.services.candidate_service import CandidateService
            from menhir.services.lifecycle_service import LifecycleService

            graph_adapter = build_graph_adapter(
                app.state.graph_backend, settings, extensions=registry
            )
            lifecycle_service = LifecycleService(
                graph_adapter=graph_adapter,
                graphiti_client=UnavailableGraphitiClient("explorer: no live Graphiti client"),
            )
            app.state.candidate_service = CandidateService(
                graph_adapter=graph_adapter, lifecycle_service=lifecycle_service,
            )
            yield
        finally:
            if owned_repo:
                release_graph_store(store)

    app = FastAPI(title="menhir explorer", version=menhir.__version__, lifespan=lifespan)
    app.mount("/explorer/static", StaticFiles(directory=str(STATIC_DIR)), name="explorer-static")

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/explorer")

    # Include the explorer router with all /explorer/* routes
    router = create_explorer_router()
    app.include_router(router)

    return app



# NO module-level `app = create_app()` here, deliberately.
#
# It used to exist, commented "for compatibility (tests only)", and no test used it: every test
# either calls the `create_app` FACTORY or patches `menhir.explorer.app.<attr>`, which goes
# through sys.modules and never touches an instance. What it did do was build a complete FastAPI
# application on EVERY import -- and the import chain runs on every production start, via
# api/server_support.py -> explorer/__init__.py -> this module -- so the `explorer_enabled` gate
# 176 lines later could not prevent it. Settings were also read during import, meaning a config
# error in a disabled subsystem could abort startup.
#
# Construct through `create_app()` or `create_explorer_router()`; both are gated by the caller.
