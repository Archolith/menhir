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

    def prepare_runtime(self) -> None:
        from menhir.infrastructure.falkor import cleanup_unlinked_twin, sweep_unlinked_reserved_twins
        from menhir.infrastructure.falkor_publish_undo import recover_publish_undo_journals

        # A publish interrupted by a crash is undone first; the twin sweep stays as a backstop.
        recover_publish_undo_journals(
            self._store.path,
            self._store.execute,
            lambda q_uuid, twin_uuid: cleanup_unlinked_twin(self._store, q_uuid=q_uuid, episode_uuid=twin_uuid),
        )
        sweep_unlinked_reserved_twins(self._store)
