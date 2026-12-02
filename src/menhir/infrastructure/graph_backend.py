"""Single backend selection seam and abstract repository factory for Menhir graph storage.

All backend-specific repository implementations live in two self-contained packages:
- ``menhir.infrastructure.neo4j_backend``  (pure Neo4j; zero FalkorDB imports or branches)
- ``menhir.infrastructure.falkor_backend`` (pure FalkorDBLite; zero Neo4j driver/Cypher imports)

This module is the ONLY place outside ``core/bootstrap.py`` that chooses between backends.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class GraphBackend(ABC):
    """Abstract factory producing a cohesive, self-contained repository family for one graph engine."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short canonical backend name ('neo4j' or 'falkor')."""

    @property
    @abstractmethod
    def store(self) -> Any:
        """Underlying graph driver/repository handle."""

    @abstractmethod
    def todos(self) -> Any: ...

    @abstractmethod
    def artifacts(self) -> Any: ...

    @abstractmethod
    def work_artifacts(self) -> Any: ...

    @abstractmethod
    def personal_memory(self) -> Any: ...

    @abstractmethod
    def candidates(self) -> Any: ...

    @abstractmethod
    def verifiers(self) -> Any: ...

    @abstractmethod
    def reversion(self) -> Any: ...

    @abstractmethod
    def episode_maintenance(self) -> Any: ...

    @abstractmethod
    def typed_assertion_repairs(self) -> Any: ...

    @abstractmethod
    def view_projection_repairs(self) -> Any: ...

    @abstractmethod
    def project_identity_bindings(self) -> Any: ...

    @abstractmethod
    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any: ...

    @abstractmethod
    def count_decisions(self) -> Any: ...

    @abstractmethod
    def turn_evidence(self) -> Any: ...

    @abstractmethod
    def build_reports(self) -> Any: ...

    @abstractmethod
    def consolidation(self) -> Any: ...

    @abstractmethod
    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any: ...

    @abstractmethod
    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]: ...

    @abstractmethod
    def resolve_structural_entities(
        self,
        project: str,
        file_paths: list[str],
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def create_anchor_edges(
        self,
        memory_uuid: str,
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
    ) -> int: ...


def build_graph_backend(store: Any) -> GraphBackend:
    """Return the self-contained ``GraphBackend`` matching ``store``."""
    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(store, FalkorLiteRepository):
        from menhir.infrastructure.falkor_backend import FalkorBackend

        return FalkorBackend(store)
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend(store)
