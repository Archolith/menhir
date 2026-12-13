"""Telemetry reads, system metadata, and operator warnings.

Part of menhir.core.backend_protocol; composed by that facade.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TelemetryBackend(Protocol):
    """Telemetry reads, system metadata, and operator warnings."""

    async def fetch_operation_stats(
        self, since_hours: int = 24
    ) -> list[dict[str, Any]]:
        """Fetch MCP operation statistics."""
        ...

    async def fetch_failure_summary(
        self, since_hours: int = 24
    ) -> dict[str, Any]:
        """Fetch failure summary."""
        ...

    async def fetch_enrichment_rate(
        self, since_hours: int = 24
    ) -> dict[str, Any]:
        """Fetch enrichment success/failure rates."""
        ...

    async def fetch_lifecycle_summary(
        self, since_hours: int = 24
    ) -> dict[str, Any]:
        """Fetch lifecycle event summary."""
        ...

    async def fetch_episode_task_events(
        self, episode_uuid: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Fetch LLM task events for an episode."""
        ...

    async def fetch_recent_failures(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch recent failure records."""
        ...

    async def fetch_recent_lifecycle_events(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch recent lifecycle events."""
        ...

    async def record_conflict_resolution(
        self,
        *,
        uuid_a: str,
        uuid_b: str,
        status: str,
        group_id: str,
        action: str,
        reviewed_by: str,
    ) -> None:
        """Record a conflict resolution in telemetry."""
        ...

    async def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        """Fetch high-level memory graph overview (node/edge counts, etc.).

        ``namespace=None`` counts every silo (operational callers); an explicit namespace scopes
        the graph counts to that tenant (CF-33).
        """
        ...

    async def get_operator_warnings(self) -> dict[str, Any]:
        """Active operator warnings: ``{"warnings": [{kind, subject, acked, ...}]}``."""
        ...

    async def acknowledge_operator_warning(
        self, kind: str, subject: str = "", actor: str = ""
    ) -> dict[str, Any]:
        """Acknowledge the active warning(s) of ``kind``; empty ``subject`` means every subject."""
        ...

    async def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        """Get circuit breaker state for LLM/embed/reranker clients."""
        ...

    async def embedding_cache_stats(self) -> dict[str, int]:
        """Get embedding cache hit/miss statistics."""
        ...

    async def get_provider_config(self) -> dict[str, Any]:
        """Get LLM/embedder provider configuration metadata."""
        ...
