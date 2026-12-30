"""Conflict and queue-processing delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendConflictQueueMixin:
    """Conflict and queue-processing delegates."""

    async def list_conflict_groups(
        self, *, status: str | None = None, limit: int = 25,
        namespace: str | None = None, group_id: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"status": status, "limit": limit, "namespace": namespace}
        if group_id is not None:
            params["group_id"] = group_id
        return await self._request("list_conflict_groups", params)

    async def resolve_conflict_group(
        self,
        group_id: str,
        *,
        action: str,
        resolution_status: str,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "resolve_conflict_group",
            {
                "group_id": group_id,
                "action": action,
                "resolution_status": resolution_status,
                "keep_uuid": keep_uuid,
                "remove_uuid": remove_uuid,
                "allow_promoted_removal": allow_promoted_removal,
                "namespace": namespace,
            },
        )

    async def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "estimate_bridges_for_nodes",
            {"node_uuids": list(node_uuids), "namespace": namespace},
        )

    async def requeue_conflicts_for_llm_review(
        self, *, from_status: str = "pending", limit: int = 50,
        namespace: str | None = None,
    ) -> int:
        return int(
            await self._request(
                "requeue_conflicts_for_llm_review",
                {"from_status": from_status, "limit": limit, "namespace": namespace},
            )
        )

    async def scan_for_conflicts(
        self, *, limit: int = 150, cursor: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "scan_for_conflicts",
            {"limit": limit, "cursor": cursor, "namespace": namespace},
        )

    async def confirm_pending_conflicts(
        self, *, limit: int = 10, verbose: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "confirm_pending_conflicts",
            {"limit": limit, "verbose": verbose, "namespace": namespace},
        )

    async def fetch_episode_processing(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        # ``namespace`` is sent only when set: absent means the explicit unscoped call, and the
        # server forces a pinned client's own namespace over whatever is sent.
        body: dict[str, Any] = {"episode_uuid": episode_uuid}
        if namespace is not None:
            body["namespace"] = namespace
        return await self._request("fetch_episode_processing", body)

    async def list_episode_processing(
        self, *, states: list[str] | None = None, limit: int = 25,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._request(
            "list_episode_processing",
            {"states": states, "limit": limit, "namespace": namespace},
        )

    async def get_queue_depth(self) -> int:
        return int(await self._request("get_queue_depth"))

    async def get_failed_enrichment_count(self) -> int:
        return int(await self._request("get_failed_enrichment_count"))

    async def force_reset_failed_episode(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> bool:
        body: dict[str, Any] = {"episode_uuid": episode_uuid}
        if namespace is not None:
            body["namespace"] = namespace
        return bool(await self._request("force_reset_failed_episode", body))

    async def force_release_episode_lease(
        self, episode_uuid: str, *, max_attempts: int | None = None,
        namespace: str | None = None,
    ) -> bool:
        body: dict[str, Any] = {"episode_uuid": episode_uuid, "max_attempts": max_attempts}
        if namespace is not None:
            body["namespace"] = namespace
        return bool(await self._request("force_release_episode_lease", body))

    async def fetch_stale_enriching_episodes(
        self, limit: int = 25
    ) -> list[dict[str, Any]]:
        return await self._request("fetch_stale_enriching_episodes", {"limit": limit})

    async def recover_stale_enrichment_leases(self, limit: int = 10) -> dict[str, int]:
        return await self._request("recover_stale_enrichment_leases", {"limit": limit})

    async def get_max_enrichment_attempts(self) -> int:
        return int(await self._request("get_max_enrichment_attempts"))

    async def recover_orphans(self, *, max_age_hours: float = 24.0, dry_run: bool = False) -> dict[str, Any]:
        return await self._request("recover_orphans", {"max_age_hours": max_age_hours, "dry_run": dry_run})

    async def fetch_session_entities(
        self, *, session_id: str | None = None, max_age_hours: float = 24.0
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_session_entities",
            {"session_id": session_id, "max_age_hours": max_age_hours},
        )
