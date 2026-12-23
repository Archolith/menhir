"""Namespace records, receipts, and flagged/recent memory reads.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

from typing import Any
from .tenancy import pinned_namespace
from .backend_shared import _to_jsonable


class RecordReadsMixin:
    """Namespace records, receipts, and flagged/recent memory reads."""

    async def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """One page of a silo's erasable records (#476). Ids are what delete_memories accepts.

        A pinned caller lists only its own silo, whatever it named.
        """
        requested = pinned_namespace() or (namespace or "").strip()
        if not requested:
            raise ValueError("namespace is required")
        safe_limit = max(1, min(int(limit), 100))
        rows = await self._off_loop(
            self.built.graph_adapter.list_namespace_records,
            requested,
            kind=kind,
            limit=safe_limit,
            after_id=after_id,
            source=source,
        )
        items = _to_jsonable(rows) or []
        return {
            "namespace": requested,
            "kind": kind,
            "items": items,
            "next_after_id": items[-1]["id"] if len(items) == safe_limit else None,
        }

    async def get_namespace_status(self, namespace: str) -> dict[str, Any]:
        """Whether *namespace* holds any record; unpinned callers also get similar spellings (#671).

        A pinned caller asks only about its own silo, and never learns other namespaces' names.
        """
        pin = pinned_namespace()
        return await self._off_loop(
            self.built.graph_adapter.namespace_status,
            pin or (namespace or ""),
            include_similar=not pin,
        )

    async def fetch_node_receipts(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        kwargs: dict[str, Any] = {}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_node_receipts, node_uuid, **kwargs
            )
        )

    async def fetch_recent_memories(
        self, limit: int = 20, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.fetch_recent_memories, **kwargs)
        )

    async def fetch_flagged_memories(
        self,
        limit: int = 50,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(self.built.graph_adapter.fetch_flagged_memories, **kwargs)
        )

    async def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        return str(
            await self._off_loop(
                self.built.graph_adapter.fetch_flagged_memory_bootstrap_version, **kwargs
            )
        )

    async def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        kwargs: dict[str, Any] = {}
        if workspace is not None:
            kwargs["workspace"] = workspace
        if namespace is not None:
            kwargs["namespace"] = namespace
        counts = await self._off_loop(
            self.built.graph_adapter.fetch_flagged_pin_counts, **kwargs
        )
        return {str(scope): int(pins) for scope, pins in dict(counts).items()}

    async def fetch_memories_by_scope(
        self, scope: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memories_by_scope, scope, **kwargs
            )
        )

    async def fetch_memories_by_type(
        self, memory_type: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"limit": limit}
        if namespace is not None:
            kwargs["namespace"] = namespace
        return _to_jsonable(
            await self._off_loop(
                self.built.graph_adapter.fetch_memories_by_type,
                memory_type,
                **kwargs,
            )
        )

    async def get_scan_fingerprint(self, project_name: str) -> str | None:
        return await self._off_loop(
            self.built.graph_adapter.get_scan_fingerprint, project_name
        )
