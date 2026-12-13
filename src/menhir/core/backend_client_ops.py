"""Operation methods for the HTTP-backed backend adapter."""

from __future__ import annotations

from typing import Any

import httpx

from menhir.domain.recall import normalize_source_memory_sources

# Topic sub-mixins composed below; bodies moved verbatim from this module.
# Importing them registers nothing by itself; the composed class below
# restores the original BackendClientOpsMixin surface.
from menhir.core.backend_client_ops_queue import BackendQueueMemoryMixin
from menhir.core.backend_client_ops_recall import BackendRecallMixin
from menhir.core.backend_client_ops_records import BackendRecordReadsMixin
from menhir.core.backend_client_ops_conflicts import BackendConflictQueueMixin
from menhir.core.backend_client_ops_operator import BackendOperatorMixin
from menhir.core.backend_client_ops_todos import BackendTodoArtifactMixin
from menhir.core.backend_client_ops_candidates import BackendTemporalCandidateMixin

__all__ = [
    'BackendClientOpsMixin',
    'annotations',
    'Any',
    'httpx',
    'normalize_source_memory_sources',
]


class BackendClientOpsMixin(
    BackendQueueMemoryMixin,
    BackendRecallMixin,
    BackendRecordReadsMixin,
    BackendConflictQueueMixin,
    BackendOperatorMixin,
    BackendTodoArtifactMixin,
    BackendTemporalCandidateMixin,
):
    """Behavior mixin holding the large HTTP operation surface."""
