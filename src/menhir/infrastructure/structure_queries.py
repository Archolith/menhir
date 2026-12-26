"""Cypher writer for structural project entities and edges.

Writes deterministic structural data directly to Neo4j -- not through
Graphiti -- so the project skeleton is always complete and reliable.

Split into topic modules (structure_queries_core and the
structure_queries_<topic> mixins); this facade owns the dataclass fields
and composes the mixins, preserving the original public surface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend

from dataclasses import (
    dataclass,
    field,
)

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.neo4j import Neo4jRepository

from menhir.infrastructure.structure_queries_core import (
    logger,
    _FUNCTION_CALLER_CAP,
    _RELATED_MEMORY_CAP,
    _TEST_FILE_NAME,
    _SUITE_RUNNERS,
    _is_suite_runner,
    _test_selection,
    _runner_by_extension,
    _cd,
    _command_for,
    _suite_command,
    _normalize_structure_path,
    _scrub_signature,
    _set_properties,
    STRUCTURE_SOURCE,
    STRUCTURE_SOURCE_CONFIDENCE,
    _INFERRED_PROJECT_ID_NAMESPACE,
    _inferred_project_id,
    _INFERRED_PROJECT_TARGET_CYPHER,
    _ENTITY_DEFAULTS,
    _symbol_path,
)
from menhir.infrastructure.structure_queries_adopt import AdoptMixin
from menhir.infrastructure.structure_queries_project import ProjectWriteMixin
from menhir.infrastructure.structure_queries_folders import FolderSaveMixin
from menhir.infrastructure.structure_queries_index import IndexMixin
from menhir.infrastructure.structure_queries_cleanup import CleanupMixin
from menhir.infrastructure.structure_queries_retire import RetireMixin
from menhir.infrastructure.structure_queries_reads import StructureReadMixin
from menhir.infrastructure.structure_queries_writes import StructureWritesMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.structure_queries.
__all__ = [
    'STRUCTURE_SOURCE',
    'STRUCTURE_SOURCE_CONFIDENCE',
    'StructureGraphWriter',
    '_ENTITY_DEFAULTS',
    '_FUNCTION_CALLER_CAP',
    '_INFERRED_PROJECT_ID_NAMESPACE',
    '_INFERRED_PROJECT_TARGET_CYPHER',
    '_RELATED_MEMORY_CAP',
    '_SUITE_RUNNERS',
    '_TEST_FILE_NAME',
    '_cd',
    '_command_for',
    '_inferred_project_id',
    '_is_suite_runner',
    '_normalize_structure_path',
    '_runner_by_extension',
    '_scrub_signature',
    '_set_properties',
    '_suite_command',
    '_symbol_path',
    '_test_selection',
    'logger',
]


@dataclass
@graph_operations("structure")
class StructureGraphWriter(
    AdoptMixin,
    ProjectWriteMixin,
    FolderSaveMixin,
    IndexMixin,
    CleanupMixin,
    RetireMixin,
    StructureReadMixin,
    StructureWritesMixin,
):
    """Cypher writer for structural project entities and edges."""

    neo4j: Neo4jRepository
    _backend: GraphBackend | None = field(default=None, kw_only=True, repr=False)
