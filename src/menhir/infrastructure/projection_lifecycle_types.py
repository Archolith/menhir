"""Structural type for the projection lifecycle objects returned by graph backends."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionPublication,
    ProjectionFreshnessCertificate,
    ProjectionWorkToken,
)


class ProjectionLifecycle(Protocol):
    """The projection lifecycle operations callers use, shared by every backend."""

    def work_key(self, definition_id: str, target: ProjectionTarget) -> str: ...

    def activate(self) -> None: ...

    def publish_definition(
        self, definition: ProjectionDefinition, *, semantic_hash: str,
    ) -> ProjectionDefinitionPublication: ...

    def dirty_targets(
        self,
        definition: ProjectionDefinition,
        targets: Sequence[ProjectionTarget],
        *,
        reason: str,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def pending(
        self, *, definition_id: str, definition_version: int, limit: int,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def commit(
        self,
        token: ProjectionWorkToken,
        *,
        derivation_id: str,
        materialize: Callable[[Any, ProjectionWorkToken], str],
    ) -> ProjectionFreshnessCertificate: ...

    def retained_work(
        self, *, definition_id: str, below_version: int, after_work_key: str = "", limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def retained_count(self, *, definition_id: str, below_version: int) -> int: ...

    def retained_token(self, work_key: str) -> ProjectionWorkToken | None: ...

    def quarantined_work(
        self, *, definition_id: str, after_work_key: str = "", limit: int = 100,
    ) -> tuple[dict[str, Any], ...]: ...

    def definition_current_version(self, definition_id: str) -> int | None: ...

    def definition_summaries(self) -> tuple[dict[str, Any], ...]: ...

    def preparation_reports(self, *, definition_id: str | None = None) -> tuple[dict[str, Any], ...]: ...

    def record_preparation_report(self, report: Mapping[str, Any], *, host: str) -> None: ...

    def resolve_retained_work_at_version(
        self, token: ProjectionWorkToken, *, current_version: int, retire: bool, reason: str,
    ) -> ProjectionWorkToken: ...

    def migrate_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...

    def retire_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...
