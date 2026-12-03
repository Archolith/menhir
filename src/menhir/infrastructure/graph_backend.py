"""Single backend selection seam and abstract repository factory for Menhir graph storage.

All backend-specific repository implementations live in two self-contained packages:
- ``menhir.infrastructure.neo4j_backend``  (pure Neo4j; zero FalkorDB imports or branches)
- ``menhir.infrastructure.falkor_backend`` (pure FalkorDBLite; zero Neo4j driver/Cypher imports)

This module is the ONLY place outside ``core/bootstrap.py`` that chooses between backends.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class GraphOperationNotImplemented(NotImplementedError):
    """The selected backend has no implementation for a named graph operation."""

    def __init__(self, backend: str, operation: str) -> None:
        self.backend = backend
        self.operation = operation
        super().__init__(f"{backend} does not implement {operation}")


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

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        """Classify derived graph data before the erasure coordinator seals the targets."""
        raise GraphOperationNotImplemented(self.name, "episodes.erasure_derived_preview")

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

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "structural.resolve_structural_entities")

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.create_anchor_edges")

    def mark_structure_files_dirty(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.mark_structure_files_dirty")

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        raise GraphOperationNotImplemented(
            self.name, "structural.mark_structure_files_dirty_unknown_project"
        )

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_memory_overview")

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.get_session_episode_neighbors")

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.timeline_page")

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.timeline_anchor")

    def explorer(self) -> Any:
        raise GraphOperationNotImplemented(self.name, "explorer")

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "retire.nominate_candidates")


def is_server_rolled_back_error(exc: BaseException) -> bool:
    """Return True when ``exc`` proves the graph server rolled the statement back."""
    try:
        from neo4j.exceptions import ClientError, TransientError
    except ImportError:
        return False
    return isinstance(exc, (ClientError, TransientError))


def open_graph_store(
    settings: Any = None,
    *,
    uri: str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    **kwargs: Any,
) -> Any:
    """Open the configured graph repository (Neo4j or FalkorDBLite) behind a single seam."""
    backend_name = str(getattr(settings, "graph_backend", "neo4j") or "neo4j").strip().lower()
    if backend_name == "falkor":
        from menhir.infrastructure.falkor import FalkorLiteRepository

        db_path = getattr(settings, "falkor_db_path", None)
        return FalkorLiteRepository(db_path, **kwargs)
    from menhir.infrastructure.neo4j import Neo4jRepository

    return Neo4jRepository(
        uri=uri if uri is not None else settings.neo4j_uri,
        database=database if database is not None else settings.neo4j_database,
        user=user if user is not None else settings.neo4j_user,
        password=password if password is not None else settings.neo4j_password,
        **kwargs,
    )


def graph_driver_errors() -> tuple[type[BaseException], ...]:
    """Return the backend driver/transport error classes caught by CLI commands."""
    errors: list[type[BaseException]] = [OSError]
    try:
        from neo4j.exceptions import DriverError, Neo4jError

        errors.extend([DriverError, Neo4jError])
    except ImportError:
        pass
    return tuple(errors)


def is_graph_unavailable_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates the graph backend is unreachable."""
    if isinstance(exc, OSError):
        return True
    try:
        from neo4j.exceptions import ServiceUnavailable

        return isinstance(exc, ServiceUnavailable)
    except ImportError:
        return False


def revocation_scope(owner_token: str | None = None) -> Any:
    """Backend-neutral re-export of saga writer revocation context."""
    from menhir.infrastructure.neo4j import revocation_scope as _revocation_scope

    return _revocation_scope(owner_token)


from menhir.infrastructure.neo4j import SagaOwnershipRevoked  # noqa: E402,F401


def build_graph_backend(store: Any) -> GraphBackend:
    """Return the self-contained ``GraphBackend`` matching ``store``."""
    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(store, FalkorLiteRepository):
        from menhir.infrastructure.falkor_backend import FalkorBackend

        return FalkorBackend(store)
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend(store)
