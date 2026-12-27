"""Namespace records, receipts, and flagged/recent memory reads.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_operations_graph_step import UndecodableGraphOperationError
from menhir.infrastructure.graph_operations_model import encodes_utf8
from menhir.services.erasure_status import describe_erase_status

from .backend_shared import _to_jsonable
from .tenancy import pinned_namespace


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

    async def erase_status(self, op_id: str, *, namespace: str = "") -> dict[str, Any]:
        """Describe one erase's journal row, bounded by the pin else *namespace*.

        An empty *namespace* with no pin means no limit, so pass None rather than "" to
        ``describe_erase_status`` (which would normalize it to the default silo).
        """
        limit = pinned_namespace() or (namespace or "").strip() or None
        if (
            not isinstance(op_id, str)
            or not op_id.strip()
            or len(op_id) > 200
            or not encodes_utf8(op_id)
        ):
            return {"found": False}
        try:
            row = await self._off_loop(self._erase_status_row, op_id)
        except UndecodableGraphOperationError:
            # Under a limit an error would show that a row with this id exists.
            if limit is None:
                raise
            return {"found": False}
        described = describe_erase_status(row, namespace=limit)
        if described is None:
            return {"found": False}
        return {"found": True, "erase": described}

    def _erase_status_row(self, op_id: str) -> dict[str, Any] | None:
        return self._erasure().journal.get(op_id)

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
        from menhir.services.preference_recall import lookup_preference_scopes

        graph = self.built.graph_adapter
        rows = _to_jsonable(await self._off_loop(graph.fetch_recent_memories, **kwargs))
        ids = [row["uuid"] for row in rows if row.get("uuid")]
        # A startup workspace selects pins, never an indexed project.
        scopes, _ = await lookup_preference_scopes(graph, ids, namespace, project=None)
        for row in rows:
            if row.get("uuid") in scopes:
                row["preference_scope"] = scopes[row["uuid"]]
        return rows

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
