"""Scheduler control, stats, and operator delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendOperatorMixin:
    """Scheduler control, stats, and operator delegates."""

    async def scheduler_force_takeover(self, reason: str) -> bool:
        return bool(await self._request("scheduler_force_takeover", {"reason": reason}))

    async def scheduler_status_snapshot(self) -> dict[str, Any] | None:
        return await self._request("scheduler_status_snapshot")

    async def scheduler_pause(self) -> bool:
        return bool(await self._request("scheduler_pause"))

    async def scheduler_resume(self) -> bool:
        return bool(await self._request("scheduler_resume"))

    async def fetch_operation_stats(
        self, since_hours: int = 24
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_operation_stats", {"since_hours": since_hours}
        )

    async def fetch_failure_summary(self, since_hours: int = 24) -> dict[str, Any]:
        return await self._request(
            "fetch_failure_summary", {"since_hours": since_hours}
        )

    async def fetch_enrichment_rate(self, since_hours: int = 24) -> dict[str, Any]:
        return await self._request(
            "fetch_enrichment_rate", {"since_hours": since_hours}
        )

    async def fetch_lifecycle_summary(self, since_hours: int = 24) -> dict[str, Any]:
        return await self._request(
            "fetch_lifecycle_summary", {"since_hours": since_hours}
        )

    async def fetch_episode_task_events(
        self, episode_uuid: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_episode_task_events", {"episode_uuid": episode_uuid, "limit": limit}
        )

    async def fetch_recent_failures(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_recent_failures", {"limit": limit, "episode_uuid": episode_uuid}
        )

    async def fetch_recent_lifecycle_events(
        self, *, limit: int = 20, episode_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_recent_lifecycle_events",
            {"limit": limit, "episode_uuid": episode_uuid},
        )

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
        await self._request(
            "record_conflict_resolution",
            {
                "uuid_a": uuid_a,
                "uuid_b": uuid_b,
                "status": status,
                "group_id": group_id,
                "action": action,
                "reviewed_by": reviewed_by,
            },
        )

    async def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        return await self._request("fetch_memory_overview", {"namespace": namespace})
