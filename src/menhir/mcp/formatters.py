"""MCP formatting helpers — pure data transforms and episode polling helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from time import monotonic, perf_counter
from typing import Any
from uuid import UUID

from menhir.core.reader_identity import normalize_reader_id as _normalize_reader_id
from menhir.domain.bootstrap_scope import WORKSPACE_BOOTSTRAP_PREFIX
from menhir.domain.models import ProcessingState
from menhir.domain.recall_provenance import provenance_label
from menhir.domain.recall_visibility import memory_lifecycle_note
from menhir.domain.utils import excerpt
from menhir.domain.verbatim_skip_status import (
    VERBATIM_SKIPPED_SUBSTAGE,
    effective_processing_row,
    overlay_effective_status,
)
from menhir.services.stale_labeling import (
    STALE_ACTION, STALE_ACTION_OUTDATED,
    STALE_ADVISORY, STALE_ADVISORY_OUTDATED, STALE_ADVISORY_STILL_VALID,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.mcp.formatters.
from menhir.mcp.formatters_core import logger, _coerce_iso, _parse_graph_datetime
from menhir.mcp.formatters_queue import (
    _require_episode_uuid, _resolve_queue_state_filter, _resolve_conflict_status_filter, _node_sort_key, _coerce_conflict_members, _count_unresolved_members,
)
from menhir.mcp.formatters_memory import (
    _FLAGGED_PIN_TEXT_LIMIT, _project_skipped_memory_rows, _stale_reason_for_row, _compact_json, _memory_lifecycle_fields, _compact_memory_item, _flagged_pin_item, _workspace_pin_fields, _flagged_pin_counts, _bd, _tf, _resolve_stale_advisory, _with_corroborated, _compact_scored_item, _with_event_time, _format_when,
)
from menhir.mcp.formatters_episode import (
    _SOURCE_SEARCH_GUIDANCE, _collect_episode_status, _episode_status_guidance, _format_episode_status, _format_row_memory,
)
from menhir.mcp.formatters_warnings import (
    _STUCK_COUNT_TTL_S, _stuck_count_cache, _standing_unrecallable_count, _legacy_operator_warnings, _fetch_operator_warnings, _caller_visible_warnings, _active_operator_warnings, _unacked_operator_warnings, _operator_warning_line, _benchmark_mode, session_start_operator_warnings, session_start_warning_lines, _queue_summary, _format_episode_watch,
)

__all__ = [
    'logger',
    '_coerce_iso',
    '_parse_graph_datetime',
    '_require_episode_uuid',
    '_resolve_queue_state_filter',
    '_resolve_conflict_status_filter',
    '_node_sort_key',
    '_coerce_conflict_members',
    '_count_unresolved_members',
    '_project_skipped_memory_rows',
    '_stale_reason_for_row',
    '_compact_json',
    '_memory_lifecycle_fields',
    '_compact_memory_item',
    '_FLAGGED_PIN_TEXT_LIMIT',
    '_flagged_pin_item',
    '_workspace_pin_fields',
    '_flagged_pin_counts',
    '_bd',
    '_tf',
    '_resolve_stale_advisory',
    '_with_corroborated',
    '_compact_scored_item',
    '_with_event_time',
    '_format_when',
    '_collect_episode_status',
    '_episode_status_guidance',
    '_SOURCE_SEARCH_GUIDANCE',
    '_format_episode_status',
    '_format_row_memory',
    '_STUCK_COUNT_TTL_S',
    '_stuck_count_cache',
    '_standing_unrecallable_count',
    '_legacy_operator_warnings',
    '_fetch_operator_warnings',
    '_caller_visible_warnings',
    '_active_operator_warnings',
    '_unacked_operator_warnings',
    '_operator_warning_line',
    '_benchmark_mode',
    'session_start_operator_warnings',
    'session_start_warning_lines',
    '_queue_summary',
    '_format_episode_watch',
    'annotations',
    'asyncio',
    'json',
    'logging',
    'os',
    'asdict',
    'is_dataclass',
    'datetime',
    'timezone',
    'monotonic',
    'perf_counter',
    'Any',
    'UUID',
    '_normalize_reader_id',
    'WORKSPACE_BOOTSTRAP_PREFIX',
    'ProcessingState',
    'provenance_label',
    'memory_lifecycle_note',
    'excerpt',
    'VERBATIM_SKIPPED_SUBSTAGE',
    'effective_processing_row',
    'overlay_effective_status',
    'STALE_ACTION',
    'STALE_ACTION_OUTDATED',
    'STALE_ADVISORY',
    'STALE_ADVISORY_OUTDATED',
    'STALE_ADVISORY_STILL_VALID',
]
