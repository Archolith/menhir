"""Bounded filesystem catalog and read-only task projection for LongMemEval benchmark runs.

Contract: bench-inspection/v1

This module reads LME run artifacts (manifest, checkpoints, provenance) from a configured
allowlisted results root via MENHIR_BENCH_RESULTS_ROOT (required; fail closed if absent).
It never writes to Neo4j or imports archolith_bench runtime code.
The configured active run, plus provenance-verified recall runs that reuse its exact graph,
may combine artifact data with live graph projections.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from menhir.domain.assertion_operations import adjusts_value, sets_value
from menhir.explorer.recall_packet_prototype import build_typed_recall_packet
from menhir.infrastructure.graph_backend import (
    GraphOperationNotImplemented,
    build_graph_backend,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.explorer.bench_runs.
from menhir.explorer.bench_runs_core import (
    logger, CONTRACT_VERSION, _SAFE_COMPONENT, _IDENTITY_FIELDS, _TEXT_KEYS, VALID_OUTCOMES, _OUTCOME_PARAM_MAP,
)
from menhir.explorer.bench_runs_helpers import (
    _safe_int, _safe_score, _is_safe_component, _read_json, BenchScore, BenchTask, BenchRun, _primary_outcome,
)
from menhir.explorer.bench_runs_checkpoint import (
    _parse_checkpoint_record, _read_checkpoint_scores, _safe_resolve, _discover_run_dirs, _read_provenance,
)
from menhir.explorer.bench_runs_identity import (
    _get_identity, _get_provenance_value, _find_checkpoint_files,
)
from menhir.explorer.bench_runs_audit import (
    _normalized_slot, _assertion_slot, _audit_slot, _read_audit, annotate_assertion_fold_outcomes, _build_memory_inventory,
)
from menhir.explorer.bench_runs_catalog import BenchRunCatalog
from menhir.explorer.bench_runs_reader import _redact_nested, BenchRunTaskReader
from menhir.explorer.bench_runs_outcomes import (
    _CACHED_CATALOG, _filtered_task_ids, _nav_neighbors, _outcome_counts, _outcome_from_primary, _normalize_outcome, default_bench_run_provider,
)

__all__ = [
    'logger',
    'CONTRACT_VERSION',
    '_safe_int',
    '_safe_score',
    '_SAFE_COMPONENT',
    '_is_safe_component',
    '_read_json',
    'BenchScore',
    'BenchTask',
    'BenchRun',
    '_primary_outcome',
    '_parse_checkpoint_record',
    '_read_checkpoint_scores',
    '_safe_resolve',
    '_discover_run_dirs',
    '_read_provenance',
    '_IDENTITY_FIELDS',
    '_get_identity',
    '_get_provenance_value',
    '_find_checkpoint_files',
    '_normalized_slot',
    '_assertion_slot',
    '_audit_slot',
    '_read_audit',
    'annotate_assertion_fold_outcomes',
    '_build_memory_inventory',
    'BenchRunCatalog',
    '_TEXT_KEYS',
    '_redact_nested',
    'BenchRunTaskReader',
    '_CACHED_CATALOG',
    '_filtered_task_ids',
    '_nav_neighbors',
    '_outcome_counts',
    'VALID_OUTCOMES',
    '_OUTCOME_PARAM_MAP',
    '_outcome_from_primary',
    '_normalize_outcome',
    'default_bench_run_provider',
    'annotations',
    'json',
    'logging',
    'os',
    're',
    'sqlite3',
    'dataclass',
    'field',
    'Path',
    'Any',
    'Callable',
    'adjusts_value',
    'sets_value',
    'build_typed_recall_packet',
    'GraphOperationNotImplemented',
    'build_graph_backend',
]
