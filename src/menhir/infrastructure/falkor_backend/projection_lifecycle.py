"""Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionNotPublishedError,
    ProjectionDefinitionPublication,
    ProjectionFreshnessAssessment,
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.infrastructure.falkor_atomic import (
    FalkorAtomicWriteUnsupported,
    FalkorWritePlan,
    compose_atomic_write,
)
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.projection_lifecycle_repository_encoding import (
    MaterializationCallback,
    _receipt_key,
    _require_nonblank,
    _target_from_json,
    _target_json,
    _unique_targets,
    _work_key,
    _work_token_from_row,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.falkor_backend.projection_lifecycle.
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    logger, _FALKOR_INDEX_DDL, _CYPHER_LITERAL_OR_COMMENT_RE, _CYPHER_WRITE_RE, _RETAINED_PREDICATE, _REPORT_FIELDS, _DIRTY_TARGETS_BODY, _DIRTY_TARGETS_RETURN, _DIRTY_TARGETS_COUNT, _DEFINITION_GUARD,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_tx import (
    _strip_cypher_literals_and_comments, FalkorTxAdapter, _DeferredWorkToken, _require_retained_version,
)
from menhir.infrastructure.falkor_backend.projection_lifecycle_definition import ProjectionDefinitionMixin
from menhir.infrastructure.falkor_backend.projection_lifecycle_pending import ProjectionPendingMixin
from menhir.infrastructure.falkor_backend.projection_lifecycle_freshness import ProjectionFreshnessMixin
from menhir.infrastructure.falkor_backend.projection_lifecycle_retained import ProjectionRetainedMixin
from menhir.infrastructure.falkor_backend.projection_lifecycle_reconcile import ProjectionReconcileMixin

__all__ = [
    'logger',
    '_FALKOR_INDEX_DDL',
    '_CYPHER_LITERAL_OR_COMMENT_RE',
    '_CYPHER_WRITE_RE',
    '_strip_cypher_literals_and_comments',
    'FalkorTxAdapter',
    '_DeferredWorkToken',
    '_RETAINED_PREDICATE',
    '_require_retained_version',
    '_REPORT_FIELDS',
    '_DIRTY_TARGETS_BODY',
    '_DIRTY_TARGETS_RETURN',
    '_DIRTY_TARGETS_COUNT',
    '_DEFINITION_GUARD',
    'FalkorProjectionLifecycleRepository',
    'annotations',
    'logging',
    're',
    'Mapping',
    'Sequence',
    'Any',
    'NoReturn',
    'ProjectionDefinition',
    'ProjectionTarget',
    'ProjectionDefinitionNotPublishedError',
    'ProjectionDefinitionPublication',
    'ProjectionFreshnessAssessment',
    'ProjectionFreshnessCertificate',
    'ProjectionLifecycleCorruptionError',
    'ProjectionWorkAlreadyCompletedError',
    'ProjectionWorkToken',
    'StaleProjectionDefinitionError',
    'StaleProjectionWorkError',
    'FalkorAtomicWriteUnsupported',
    'FalkorWritePlan',
    'compose_atomic_write',
    'falkor_cutoff',
    'falkor_now',
    'GraphExecutor',
    'MaterializationCallback',
    '_receipt_key',
    '_require_nonblank',
    '_target_from_json',
    '_target_json',
    '_unique_targets',
    '_work_key',
    '_work_token_from_row',
]


class FalkorProjectionLifecycleRepository(
    ProjectionDefinitionMixin,
    ProjectionPendingMixin,
    ProjectionFreshnessMixin,
    ProjectionRetainedMixin,
    ProjectionReconcileMixin,
):
    """Self-contained FalkorDBLite implementation of ProjectionLifecycleRepository."""

    def __init__(self, repo: GraphExecutor, *, commit_timeout_s: float | None = None) -> None:
        self._repo = repo
        self._commit_timeout_s = commit_timeout_s

    @staticmethod
    def work_key(definition_id: str, target: ProjectionTarget) -> str:
        return _work_key(_require_nonblank("definition_id", definition_id), target)

    @staticmethod
    def _lock_key(definition_id: str) -> str:
        return f"projection:{definition_id}"

    def activate(self) -> None:
        for ddl in _FALKOR_INDEX_DDL:
            try:
                self._repo.execute(ddl)
            except Exception as exc:
                if "already indexed" not in str(exc).lower():
                    raise
