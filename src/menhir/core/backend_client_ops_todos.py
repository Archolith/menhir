"""Todo and artifact delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendTodoArtifactMixin:
    """Todo and artifact delegates."""

    async def get_operator_warnings(self) -> dict[str, Any]:
        return await self._request("get_operator_warnings")

    async def acknowledge_operator_warning(
        self, kind: str, subject: str = "", actor: str = ""
    ) -> dict[str, Any]:
        return await self._request(
            "acknowledge_operator_warning",
            {"kind": kind, "subject": subject, "actor": actor},
        )

    async def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        return await self._request("circuit_breaker_snapshots")

    async def embedding_cache_stats(self) -> dict[str, int]:
        return await self._request("embedding_cache_stats")

    async def get_provider_config(self) -> dict[str, Any]:
        return await self._request("get_provider_config")

    async def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "create_todo",
            {
                "content": content,
                "code_ref": code_ref,
                "priority": priority,
                "source": source,
                "episode_uuid": episode_uuid,
                "structure_project": structure_project,
                "due_date": due_date,
                "namespace": namespace,
            },
        )

    async def list_todos(
        self, *, status: str = "open", limit: int = 50, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "list_todos", {"status": status, "limit": limit, "namespace": namespace}
        )

    async def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return await self._request("get_todo", {"uuid": uuid, "namespace": namespace})

    async def get_artifact(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return await self._request(
            "get_artifact", {"artifact_uuid": artifact_uuid, "namespace": namespace}
        )

    async def list_artifacts(
        self,
        *,
        artifact_type: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return await self._request(
            "list_artifacts",
            {
                "artifact_type": artifact_type,
                "status": status,
                "namespace": namespace,
                "limit": limit,
            },
        )

    async def list_artifact_questions(
        self,
        *,
        artifact_uuid: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return await self._request(
            "list_artifact_questions",
            {
                "artifact_uuid": artifact_uuid,
                "status": status,
                "namespace": namespace,
                "limit": limit,
            },
        )

    async def get_artifact_relationships(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        params: dict[str, Any] = {"artifact_uuid": artifact_uuid}
        if namespace is not None:
            params["namespace"] = namespace
        return await self._request("get_artifact_relationships", params)

    async def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]:
        return await self._request(
            "link_artifacts",
            {"source_uuid": source_uuid, "target_uuid": target_uuid, "relation": relation},
        )

    async def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]:
        return await self._request(
            "supersede_artifact", {"new_uuid": new_uuid, "old_uuid": old_uuid}
        )

    async def transition_artifact_status(
        self, artifact_uuid: str, to_status: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "transition_artifact_status",
            {
                "artifact_uuid": artifact_uuid,
                "to_status": to_status,
                "namespace": namespace,
            },
        )

    async def fetch_artifact_corpus_audit(
        self,
        *,
        repo_path: str,
        repository: str,
        from_commit: str | None = None,
        conflict_limit: int = 25,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "fetch_artifact_corpus_audit",
            {
                "repo_path": repo_path,
                "repository": repository,
                "from_commit": from_commit,
                "conflict_limit": conflict_limit,
                "namespace": namespace,
            },
        )

    async def relocate_artifact_source(
        self,
        *,
        artifact_uuid: str,
        old_path: str,
        new_path: str,
        repository: str | None = None,
        medium: str = "markdown",
        expected_old_integrity: str = "",
        observed_integrity: str = "",
    ) -> dict[str, Any]:
        return await self._request(
            "relocate_artifact_source",
            {
                "artifact_uuid": artifact_uuid,
                "old_path": old_path,
                "new_path": new_path,
                "repository": repository,
                "medium": medium,
                "expected_old_integrity": expected_old_integrity,
                "observed_integrity": observed_integrity,
            },
        )

    async def close_todo(self, uuid: str) -> bool:
        return bool(await self._request("close_todo", {"uuid": uuid}))

    async def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]:
        return await self._request(
            "supersede_todo", {"old_uuid": old_uuid, "new_uuid": new_uuid}
        )

    async def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return await self._request(
            "resolve_todo", {"todo_uuid": todo_uuid, "memory_uuid": memory_uuid}
        )

    async def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return await self._request(
            "reopen_todo", {"todo_uuid": todo_uuid, "memory_uuid": memory_uuid}
        )

    async def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]:
        return await self._request(
            "link_memory_to_todo",
            {"memory_uuid": memory_uuid, "todo_uuid": todo_uuid, "relation": relation},
        )

    async def delete_todo(self, uuid: str) -> bool:
        return bool(await self._request("delete_todo", {"uuid": uuid}))

    async def close_stale_todos(
        self, *, older_than_days: int = 60, dry_run: bool = True, namespace: str | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "close_stale_todos",
            {"older_than_days": older_than_days, "dry_run": dry_run, "namespace": namespace},
        )
