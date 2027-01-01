"""Recall and read operations.

Part of menhir.core.backend_protocol; composed by that facade.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class RecallBackend(Protocol):
    """Recall and read operations."""

    async def recall(
        self,
        query: str,
        *,
        preset: str = "knowledge",
        limit: int = 10,
        limit_is_explicit: bool = False,
        include_session: bool = False,
        file_context: str | None = None,
        file_context_project: str | None = None,
        namespace: str | None = None,
        include_invalidated: bool = False,
        trace: bool = False,
        source_memory_limit: int | None = None,
        counted_verdict_limit: int | None = None,
        include_warden_status: bool = False,
        source_memory_sources: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search memory graph. Returns RecallResult-shaped dict."""
        ...

    async def recall_history(
        self,
        query: str,
        *,
        namespace: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Drill-down: matching source memories oldest first. Returns
        RecallHistoryResult-shaped dict."""
        ...

    async def get_scalar_view_items(
        self,
        *,
        view_uuid: str,
        namespace: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Drill-down: page the items a scalar View was built from."""
        ...

    async def recall_timeline(
        self,
        *,
        namespace: str | None = None,
        query: str | None = None,
        subject: str | None = None,
        at: str | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        around: str | None = None,
        cursor: str | None = None,
        direction: str = "both",
        limit: int = 10,
        detail: str = "headline",
        facts: bool = False,
        history_view: str | None = None,
        history_offset: int | None = None,
        history_limit: int = 10,
    ) -> dict[str, Any]:
        """On-demand time navigation over recorded memory time. Returns
        TimelineResult-shaped dict."""
        ...

    async def get_entity_profile(
        self,
        *,
        subject: str,
        namespace: str | None = None,
        changes: str = "latest",
    ) -> dict[str, Any]:
        """What is currently known about one entity (uuid or name) and what each
        current item replaced. Returns EntityProfile-shaped dict."""
        ...

    async def list_entities(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """The ordinary entities in one namespace, optionally of one kind, in name
        order. Returns ``{"entities": [...], "next_cursor": str | None}``."""
        ...

    async def list_merge_proposals(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """The identity proposals Menhir recorded for a merge pair, one row per pair, read-only.

        Returns ``{"proposals": [...], "truncated": bool, "sampled": bool, "total": int | None}``.
        ``truncated``/``sampled`` are True when a fixed scan cap was reached, and ``total`` is
        exact only when neither was, so a truncated read is never reported as an exact total."""
        ...

    async def list_split_suggestions(
        self,
        *,
        namespace: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """The split suggestions Menhir recorded for an entity, read-only.

        Returns ``{"suggestions": [...], "sampled": bool, "total": int | None}``. ``sampled`` is
        True when a fixed scan cap was reached, and ``total`` is exact only when it was not, so a
        sampled read is never reported as an exact total."""
        ...

    async def build_context(
        self,
        query: str,
        *,
        max_tokens: int = 4000,
        preset: str = "knowledge",
        session_id: str | None = None,
        include_scores: bool = False,
        namespace: str | None = None,
        include_warden_status: bool = False,
        exclude_todo_uuids: list[str] | set[str] | None = None,
        update_access: bool = True,
        limit: int | None = None,
        counted_verdict_limit: int | None = None,
    ) -> dict[str, Any]:
        """Build a context pack; hooks pass update_access=False to avoid reinforcing results."""
        ...

    async def view_entropy(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        top_k: int = 20,
        max_views: int = 50,
    ) -> dict[str, Any]:
        """D0 view-reachability probe: for each current View, the rank + footprint at
        which recall returns the View's own canonical surface. Deterministic, LLM-free,
        read-only (does not bump access stats). Returns {"summary": ..., "views": [...]}."""
        ...

    async def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch a single memory node by UUID, optionally restricted to one namespace."""
        ...

    async def list_namespace_records(
        self,
        namespace: str,
        *,
        kind: str = "memory",
        limit: int = 50,
        after_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """One page of a silo's erasable records of one kind, keyed by the id an erase takes."""
        ...

    async def get_namespace_status(self, namespace: str) -> dict[str, Any]:
        """``{namespace, known, similar}``: whether any record carries exactly this namespace."""
        ...

    async def erase_status(self, op_id: str, *, namespace: str = "") -> dict[str, Any]:
        """What happened to one erase: ``{found, erase?}`` from its journal row, read-only."""
        ...

    async def fetch_recent_memories(
        self, limit: int = 20, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch most recent memory nodes."""
        ...

    async def fetch_flagged_memories(
        self,
        limit: int = 50,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch permanently flagged memory nodes."""
        ...

    async def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        """Get the current version hash of flagged memories."""
        ...

    async def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        """Count the startup pins a bootstrap read selects, keyed by bootstrap scope."""
        ...

    async def fetch_memories_by_scope(
        self, scope: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch memories filtered by scope, optionally restricted to one namespace."""
        ...

    async def fetch_memories_by_type(
        self, memory_type: str, limit: int = 20, *, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch memories filtered by type, optionally restricted to one namespace."""
        ...

    async def get_scan_fingerprint(self, project_name: str) -> str | None:
        """Get the last scan fingerprint for a project."""
        ...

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
        """Read a file and ingest it as a document entity + narrative episode.

        Returns {
            "entity_written": bool,
            "structure_project": str,
            "structure_path": str,
            "content_length": int,
            "narrative": str,  # full content for caller to queue as episode
        }
        """
        ...
