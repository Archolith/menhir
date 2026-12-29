"""Self-contained Neo4j backend package (zero FalkorDB imports or branches).

Split into topic modules (core and the <topic> mixins in this package);
this facade owns connection probing, construction, and driver creation,
and composes the mixins preserving the original public surface.
"""

from __future__ import annotations

from typing import (
    Any,
    ClassVar,
)

from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.neo4j_version import (
    guard_connections,
    guard_connections_async,
)

from menhir.infrastructure.neo4j_backend.core import (
    _SUBJECT_EXPORT_NAMESPACE,
    _portable_replay_properties,
)
from menhir.infrastructure.neo4j_backend.factories import FactoriesMixin
from menhir.infrastructure.neo4j_backend.projections import ProjectionMixin
from menhir.infrastructure.neo4j_backend.memory_reads import MemoryReadMixin
from menhir.infrastructure.neo4j_backend.schema_structure import SchemaStructureMixin
from menhir.infrastructure.neo4j_backend.timeline_replay import TimelineReplayMixin
from menhir.infrastructure.neo4j_backend.entity_reads import EntityReadMixin
from menhir.infrastructure.neo4j_backend.pending_reads import PendingReadMixin
from menhir.infrastructure.neo4j_backend.backend_reads import BackendReadsMixin


# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.neo4j_backend.
__all__ = [
    'Neo4jBackend',
    '_SUBJECT_EXPORT_NAMESPACE',
    '_portable_replay_properties',
]


class Neo4jBackend(FactoriesMixin, ProjectionMixin, MemoryReadMixin, SchemaStructureMixin, TimelineReplayMixin, EntityReadMixin, PendingReadMixin, BackendReadsMixin, GraphBackend):
    """Concrete ``GraphBackend`` producing pure Neo4j repository implementations."""

    @staticmethod
    def _probe_connection(uri: str, user: str, password: str) -> bool:
        from menhir.infrastructure.neo4j import (
            DRIVER_NOTIFICATION_CONFIG,
            GraphDatabase,
        )

        if GraphDatabase is None:
            raise RuntimeError("Neo4j driver is unavailable")
        driver = GraphDatabase.driver(
            uri, auth=(user, password), connection_timeout=5.0, **DRIVER_NOTIFICATION_CONFIG
        )
        try:
            guard_connections(driver)
            with driver.session() as session:
                row = session.run("RETURN 1 AS ok").single()
                return bool(row and row.get("ok") == 1)
        finally:
            driver.close()

    cypher_engine: ClassVar[str] = "neo4j"

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "neo4j"

    @property
    def store(self) -> Any:
        return self._store

    def build_graphiti_driver(self) -> Any:
        from graphiti_core.driver.neo4j_driver import Neo4jDriver

        from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations

        class MenhirNeo4jDriver(Neo4jDriver):
            """Neo4jDriver whose searches run through Menhir's operations, one instance for life.

            ``clone`` is the base ``GraphDriver.clone`` (returns self), so a clone searches the same way.

            The base constructor schedules an index build as a background task; it cannot run
            before this constructor returns, so guarding the client here covers it too.
            """

            _menhir_search_ops: MenhirSearchOperations | None = None

            def __init__(self, uri: str, user: str, password: str, database: str) -> None:
                super().__init__(uri=uri, user=user, password=password, database=database)
                guard_connections_async(self.client)

            @property
            def search_ops(self) -> MenhirSearchOperations:
                ops = self._menhir_search_ops
                if ops is None:
                    ops = self._menhir_search_ops = MenhirSearchOperations()
                return ops

        return MenhirNeo4jDriver(
            uri=self._store.uri,
            user=self._store.user,
            password=self._store.password,
            database=self._store.database,
        )

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        rows = self._store.execute(
            "CALL db.info() YIELD id, creationDate RETURN id, toString(creationDate) AS created",
        )
        if not rows:
            return None
        created = rows[0].get("created")
        return str(rows[0]["id"]), str(created) if created is not None else None
