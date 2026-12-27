"""Self-contained FalkorDBLite backend package (zero Neo4j driver/Cypher imports).

Split into topic modules (core and the <topic> mixins in this package);
this facade owns construction/driver access and composes the mixins
preserving the original public surface.
"""

from __future__ import annotations

from typing import Any, ClassVar

from menhir.infrastructure.graph_backend import GraphBackend

from menhir.infrastructure.falkor_backend.core import (
    _EPISODE_REPLAY_INSTANTS,
    _SUBJECT_EXPORT_NAMESPACE,
    _encode_replay_seed_instant,
    _typed_replay_instants,
)
from menhir.infrastructure.falkor_backend.factories import FactoriesMixin
from menhir.infrastructure.falkor_backend.coverage_structure import CoverageStructureMixin
from menhir.infrastructure.falkor_backend.memory_reads import MemoryReadsMixin
from menhir.infrastructure.falkor_backend.schema_namespaces import SchemaNamespaceMixin
from menhir.infrastructure.falkor_backend.structure_writes import StructureWritesMixin
from menhir.infrastructure.falkor_backend.timeline import TimelineMixin
from menhir.infrastructure.falkor_backend.fences_factories import FencesFactoriesMixin
from menhir.infrastructure.falkor_backend.exports_reads import ExportsReadsMixin
from menhir.infrastructure.falkor_backend.timeline_replay import TimelineReplayMixin
from menhir.infrastructure.falkor_backend.reads_provenance import ReadsProvenanceMixin
from menhir.infrastructure.falkor_backend.verbatim_replay import VerbatimReplayMixin
from menhir.infrastructure.falkor_backend.backend_reads import BackendReadsMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.falkor_backend.
__all__ = [
    'FalkorBackend',
    '_EPISODE_REPLAY_INSTANTS',
    '_SUBJECT_EXPORT_NAMESPACE',
    '_encode_replay_seed_instant',
    '_typed_replay_instants',
]


class FalkorBackend(
    FactoriesMixin,
    CoverageStructureMixin,
    MemoryReadsMixin,
    SchemaNamespaceMixin,
    StructureWritesMixin,
    TimelineMixin,
    FencesFactoriesMixin,
    ExportsReadsMixin,
    TimelineReplayMixin,
    ReadsProvenanceMixin,
    VerbatimReplayMixin,
    BackendReadsMixin,
    GraphBackend,
):
    """Concrete ``GraphBackend`` producing self-contained FalkorDBLite repositories."""

    cypher_engine: ClassVar[str] = "falkor"

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "falkor"

    @property
    def store(self) -> Any:
        return self._store

    def build_graphiti_driver(self) -> Any:
        return self._store.graphiti_driver()

    def snapshot_store_identity(self) -> tuple[str, str]:
        return self._store.snapshot_store_identity()

    async def graphiti_schema_settled(self) -> None:
        await self._store.graphiti_schema_settled()

    def prepare_runtime(self) -> None:
        from menhir.infrastructure.falkor import sweep_unlinked_reserved_twins

        sweep_unlinked_reserved_twins(self._store)

    def clear_old_repair_receipts(self) -> int:
        from menhir.infrastructure.view_erase_cleanup import clear_old_receipts

        return clear_old_receipts(self._store)
