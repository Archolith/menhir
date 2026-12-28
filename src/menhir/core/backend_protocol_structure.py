"""Project-structure scanning and conflict operations.

Part of menhir.core.backend_protocol; composed by that facade.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class StructureBackend(Protocol):
    """Project-structure scanning and conflict operations."""

    async def scan_and_write_project(
        self,
        path: str,
        *,
        name: str | None,
        force: bool,
        session_id: str,
        user_id: str,
        force_identity: bool = False,
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
        function_folders: list[str] | None = None,
        narrative_namespace: str | None = None,
    ) -> dict[str, Any]:
        """Run the project scanner server-side and write the structure graph.

        Returns {"counts": {"entities": N, "edges": M}, "narrative": str, "skipped": bool}.
        Skipped is True when the fingerprint is unchanged and force is False. The narrative is
        returned then only if the scan that wrote the structure was to save the same text in the
        same narrative_namespace, so the caller can queue what that run did not get to.
        function_folders is kept for later scans; None leaves the stored choice as it is.
        """
        ...

    async def write_project_structure(
        self,
        scan: dict[str, Any],
        *,
        session_id: str,
        user_id: str,
    ) -> dict[str, int]:
        """Write project structure scan to graph. Returns counts dict.

        RuntimeProvider: accepts ProjectScanResult.model_dump() or equivalent.
        BackendClient: sends the dict as JSON body.
        Callers must serialize ProjectScanResult before passing to this method.
        """
        ...

    async def query_structure(
        self,
        project: str,
        query_type: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | list[Any]:
        """Query project structure graph.

        params contains query-type-specific arguments (path_filter, file_path,
        file_paths, etc.) as a flat dict. Replaces **kwargs for serializability.
        """
        ...

    async def list_conflict_groups(
        self, *, status: str | None = None, limit: int = 25,
        namespace: str | None = None, group_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List conflict groups, optionally filtered by status, namespace and group_id."""
        ...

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
        """Resolve a conflict group, optionally restricted to one namespace."""
        ...

    async def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        """Read-only upper bound on the bridges removing these nodes would create.

        Returns ``neighbour_counts``, ``estimated_edges`` and ``over_cap`` (hubs that get no bridge).
        """
        ...

    async def requeue_conflicts_for_llm_review(
        self, *, from_status: str = "pending", limit: int = 50,
        namespace: str | None = None,
    ) -> int:
        """Requeue conflict groups for LLM review. Returns count requeued."""
        ...

    async def scan_for_conflicts(
        self, *, limit: int = 150, cursor: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Scan for new conflicts. Returns scan result dict."""
        ...

    async def confirm_pending_conflicts(
        self, *, limit: int = 10, verbose: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Run LLM review on pending conflicts. Returns review result dict."""
        ...
