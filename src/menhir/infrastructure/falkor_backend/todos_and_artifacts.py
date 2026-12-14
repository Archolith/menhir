"""Self-contained FalkorDBLite repositories for Todo, Artifact, and WorkArtifact."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.artifact_reconciliation import (
    ARTIFACT_SOURCE_SCHEMA_VERSION,
    INTEGRITY_ALGORITHM,
    ResolutionStatus,
    VersionKind,
    locator_key,
)

from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    TenancyScheme,
    tenant_scope_cypher,
    namespace_spellings,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.todo_location import code_ref_file_predicate, parse_code_ref
from menhir.domain.work_artifact import ArtifactMedium
from menhir.infrastructure.base.artifact_create import (
    artifact_create_params,
    artifact_create_result,
)
from menhir.infrastructure.base.work_artifact_base import BaseWorkArtifactRepository
from menhir.infrastructure.falkor import decode_instant, encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.paths import default_workspace_marker
from menhir.infrastructure.schema import ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.falkor_backend.todos_and_artifacts.
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import (
    _TODO_NAMESPACE, RESOLUTION_RESOLVED, RESOLUTION_UNRESOLVED, _TODO_LINK_RELATIONS, _TODO_LIFECYCLE_RELATIONS, _ALL_TODO_INBOUND_EDGES, _SEARCH_SCAN_CAP, _STOPWORDS, _query_words, _TODO_STALE_DAYS, _SUPERSESSION_EDGE, _VALID_PRIORITIES, _ARTIFACT_TRUSTED_CONFIDENCE, _ARTIFACT_RECONCILIATION_CONSTRAINTS, _age_days,
)
from menhir.infrastructure.falkor_backend.todos_and_artifacts_todo_create import FalkorTodoCreateMixin
from menhir.infrastructure.falkor_backend.todos_and_artifacts_todo_read import FalkorTodoReadMixin
from menhir.infrastructure.falkor_backend.todos_and_artifacts_todo_lifecycle import FalkorTodoLifecycleMixin
from menhir.infrastructure.falkor_backend.todos_and_artifacts_artifacts import FalkorArtifactRepository
from menhir.infrastructure.falkor_backend.todos_and_artifacts_work import FalkorWorkArtifactRepository

__all__ = [
    '_TODO_NAMESPACE',
    'RESOLUTION_RESOLVED',
    'RESOLUTION_UNRESOLVED',
    '_TODO_LINK_RELATIONS',
    '_TODO_LIFECYCLE_RELATIONS',
    '_ALL_TODO_INBOUND_EDGES',
    '_SEARCH_SCAN_CAP',
    '_STOPWORDS',
    '_query_words',
    '_TODO_STALE_DAYS',
    '_SUPERSESSION_EDGE',
    '_VALID_PRIORITIES',
    '_ARTIFACT_TRUSTED_CONFIDENCE',
    '_ARTIFACT_RECONCILIATION_CONSTRAINTS',
    '_age_days',
    'FalkorTodoRepository',
    'FalkorArtifactRepository',
    'FalkorWorkArtifactRepository',
    'annotations',
    're',
    'time',
    'UTC',
    'datetime',
    'timedelta',
    'Any',
    'uuid4',
    'DEFAULT_NAMESPACE',
    'TenancyScheme',
    'tenant_scope_cypher',
    'namespace_spellings',
    'namespace_to_group_id',
    'normalize_namespace',
    'stamped_namespace',
    'ensure_scrubbed',
    'code_ref_file_predicate',
    'parse_code_ref',
    'ArtifactMedium',
    'ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS',
    'ARTIFACT_SOURCE_SCHEMA_VERSION',
    'INTEGRITY_ALGORITHM',
    'ResolutionStatus',
    'VersionKind',
    'locator_key',
    'graph_operations',
    'artifact_create_params',
    'artifact_create_result',
    'BaseWorkArtifactRepository',
    'decode_instant',
    'encode_instant',
    'falkor_now',
    'default_workspace_marker',
]


@graph_operations("todos")
class FalkorTodoRepository(
    FalkorTodoCreateMixin,
    FalkorTodoReadMixin,
    FalkorTodoLifecycleMixin,
):
    """Self-contained FalkorDBLite implementation of the Todo repository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo
