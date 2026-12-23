"""Backend-neutral standard openCypher base for WorkArtifactRepository.

Split into topic modules (work_artifact_base_core and the
work_artifact_base_<topic> mixins); this facade owns the class header,
constraint-error registry, and constructor, and composes the mixins,
preserving the original public surface.
"""

from __future__ import annotations

from abc import ABC
from typing import Any

from menhir.domain.namespace import normalize_namespace

from menhir.infrastructure.base.work_artifact_base_core import _safe_namespace_filter
from menhir.infrastructure.base.work_artifact_base_write import WriteMixin
from menhir.infrastructure.base.work_artifact_base_snapshots import SnapshotMixin
from menhir.infrastructure.base.work_artifact_base_sources import SourceMixin
from menhir.infrastructure.base.work_artifact_base_register import RegisterMixin
from menhir.infrastructure.base.work_artifact_base_relationships import (
    RelationshipMixin,
)
from menhir.infrastructure.base.work_artifact_base_questions import QuestionMixin
from menhir.infrastructure.base.work_artifact_base_declarations import DeclarationMixin
from menhir.infrastructure.base.work_artifact_base_reads import ReadMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.base.work_artifact_base.
__all__ = [
    'BaseWorkArtifactRepository',
    '_safe_namespace_filter',
    'normalize_namespace',
]


class BaseWorkArtifactRepository(WriteMixin, SnapshotMixin, SourceMixin, RegisterMixin, RelationshipMixin, QuestionMixin, DeclarationMixin, ReadMixin, ABC):
    """Backend-neutral standard openCypher CRUD for :WorkArtifact nodes."""

    _CONSTRAINT_ERRORS: tuple[type[BaseException], ...] = ()

    def _is_constraint_error(self, exc: BaseException) -> bool:
        return bool(self._CONSTRAINT_ERRORS) and isinstance(exc, self._CONSTRAINT_ERRORS)

    neo4j: Any  # Neo4jRepository

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j
        self._known_projects_cache: frozenset[str] | None = None
