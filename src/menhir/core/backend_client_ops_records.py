"""Record listing, flagged/recent reads, ingest, and structure delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendRecordReadsMixin:
    """Record listing, flagged/recent reads, ingest, and structure delegates."""

    async def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "list_namespace_records",
            {
                "namespace": namespace,
                "kind": kind,
                "limit": limit,
                "after_id": after_id,
                "source": source,
            },
        )

    async def get_namespace_status(self, namespace: str) -> dict[str, Any]:
        return await self._request("get_namespace_status", {"namespace": namespace})

    async def erase_status(self, op_id: str, *, namespace: str = "") -> dict[str, Any]:
        return await self._request(
            "erase_status", {"op_id": op_id, "namespace": namespace}
        )

    async def fetch_node_receipts(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {"node_uuid": node_uuid}
        if namespace is not None:
            params["namespace"] = namespace
        return await self._request("fetch_node_receipts", params)

    async def fetch_recent_memories(
        self, limit: int = 20, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_recent_memories", {"limit": limit, "namespace": namespace}
        )

    async def fetch_flagged_memories(
        self,
        limit: int = 50,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_flagged_memories",
            {"limit": limit, "workspace": workspace, "namespace": namespace},
        )

    async def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        return str(
            await self._request(
                "fetch_flagged_memory_bootstrap_version",
                {"workspace": workspace, "namespace": namespace},
            )
        )

    async def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        counts = await self._request(
            "fetch_flagged_pin_counts",
            {"workspace": workspace, "namespace": namespace},
        )
        return {str(scope): int(pins) for scope, pins in dict(counts or {}).items()}

    async def fetch_memories_by_scope(
        self, scope: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_memories_by_scope",
            {"scope": scope, "limit": limit, "namespace": namespace},
        )

    async def fetch_memories_by_type(
        self, memory_type: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._request(
            "fetch_memories_by_type",
            {"memory_type": memory_type, "limit": limit, "namespace": namespace},
        )

    async def get_scan_fingerprint(self, project_name: str) -> str | None:
        return await self._request(
            "get_scan_fingerprint", {"project_name": project_name}
        )

    async def ingest_document(
        self,
        path: str,
        *,
        project: str | None,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "ingest_document",
            {
                "path": path,
                "project": project,
                "session_id": session_id,
                "user_id": user_id,
                "document_type": document_type,
                "identity_action": identity_action,
                "adopt_project_id": adopt_project_id,
            },
        )

    async def scan_and_write_project(
        self, path: str, *, name: str | None, force: bool, session_id: str, user_id: str,
        force_identity: bool = False,
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
        function_folders: list[str] | None = None,
        narrative_namespace: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "scan_and_write_project",
            {
                "path": path,
                "name": name,
                "force": force,
                "session_id": session_id,
                "user_id": user_id,
                "force_identity": force_identity,
                "identity_action": identity_action,
                "adopt_project_id": adopt_project_id,
                # Sent only when set: an older server refuses an argument it does not know.
                **({} if function_folders is None else {"function_folders": function_folders}),
                **({"narrative_namespace": narrative_namespace} if narrative_namespace else {}),
            },
        )

    async def write_project_structure(
        self, scan: dict[str, Any], *, session_id: str, user_id: str
    ) -> dict[str, int]:
        return await self._request(
            "write_project_structure",
            {"scan": scan, "session_id": session_id, "user_id": user_id},
        )

    async def query_structure(
        self, project: str, query_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        return await self._request(
            "query_structure",
            {"project": project, "query_type": query_type, "params": params or {}},
        )
