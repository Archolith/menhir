"""Operation methods for the in-process backend adapter."""

from __future__ import annotations

import logging
from typing import Any

from menhir.domain.namespace import DEFAULT_NAMESPACE, namespace_to_group_id
from menhir.domain.recall import normalize_source_memory_sources, parse_query_preset
from menhir.domain.session import new_session
from menhir.infrastructure.text_io import read_text_utf8
from menhir.services.project_ingest import build_project_narrative

from .request_context import get_request_session, get_request_tier
from .tenancy import pinned_namespace, require_own_object
from .backend_shared import (
    _project_scan_from_dict,
    _push_background_error,
    _to_jsonable,
)

# Topic sub-mixins composed below; bodies moved verbatim from this module.
from .backend_runtime_data_ops_queue import QueueMixin
from .backend_runtime_data_ops_admin import NamespaceMemoryAdminMixin
from .backend_runtime_data_ops_delete import NamespaceDeleteMixin
from .backend_runtime_data_ops_recall import RecallReadsMixin
from .backend_runtime_data_ops_records import RecordReadsMixin
from .backend_runtime_data_ops_ingest import IngestScanMixin
from .backend_runtime_data_ops_structure import StructureOpsMixin

logger = logging.getLogger(__name__)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.core.backend_runtime_data_ops.
__all__ = [
    'RuntimeProviderDataOpsMixin',
    'QueueMixin',
    'NamespaceMemoryAdminMixin',
    'NamespaceDeleteMixin',
    'RecallReadsMixin',
    'RecordReadsMixin',
    'IngestScanMixin',
    'StructureOpsMixin',
    'logger',
    'Any',
    'DEFAULT_NAMESPACE',
    'namespace_to_group_id',
    'normalize_source_memory_sources',
    'parse_query_preset',
    'new_session',
    'read_text_utf8',
    'build_project_narrative',
    'get_request_session',
    'get_request_tier',
    'pinned_namespace',
    'require_own_object',
    '_project_scan_from_dict',
    '_push_background_error',
    '_to_jsonable',
]


class RuntimeProviderDataOpsMixin(
    QueueMixin,
    NamespaceMemoryAdminMixin,
    NamespaceDeleteMixin,
    RecallReadsMixin,
    RecordReadsMixin,
    IngestScanMixin,
    StructureOpsMixin,
):
    """Read/ingest/structure operations for the in-process backend adapter."""
