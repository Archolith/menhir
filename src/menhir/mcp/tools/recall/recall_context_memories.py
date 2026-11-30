"""MCP tool: recall_context_memories."""

from __future__ import annotations

from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.bootstrap_scope import bootstrap_selection
from menhir.domain.structural_memory import is_structural_memory_row
from menhir.mcp.formatters import (
    _compact_memory_item,
    _normalize_reader_id,
    session_start_warning_lines,
)
from menhir.mcp.lifecycle import _has_recent_flagged_bootstrap_read
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts import ToolScope
from menhir.mcp.namespace_note import namespace_note
from menhir.mcp.telemetry.tracker import McpToolRefusal


async def recall_context_memories(
    reader_id: str = "default",
    query: str = "",
    preset: str = "knowledge",
    limit: int | None = None,
    recent_limit: int = 5,
    namespace: str = "",
    workspace: str = "",
    include_warden_status: bool = False,
    session_id: str | None = None,
) -> str:
    """Read non-flagged startup context memories (recent + relevant).

    This call requires a prior `read_flagged_memories(reader_id=...)` for the
    current flagged-memory version.

    Args:
        reader_id: Stable bot/client identifier used for bootstrap gating.
        query: Optional natural-language query for relevant context retrieval.
        preset: Ranking preset for relevant retrieval when query is provided.
        limit: Max relevant results to return (default 5). An explicit limit overrides the default rerank cap, up to 50 results.
        recent_limit: Max recent context rows to include (default: 5). Set to 0 to skip the recent lane entirely.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        workspace: Registered key selecting general + workspace bootstrap pins.
        include_warden_status: Detailed checks for the ranked relevant lane only (default false); recent bootstrap rows are outside those checks.
        session_id: Optional conversation ID supplied by the prompt hook to share noticing alerts.

    Returns:
        Context bundle with relevant and recent non-flagged memories.
    """

    return await RecallContextMemoriesTool().execute(
        reader_id=reader_id,
        query=query,
        preset=preset,
        limit=limit,
        recent_limit=recent_limit,
        namespace=namespace,
        workspace=workspace,
        include_warden_status=include_warden_status,
        session_id=session_id,
    )


class RecallContextMemoriesTool(BaseJsonTool):
    name = "recall_context_memories"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Recall Context Memories"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "Read non-flagged startup context memories."

    async def endpoint(
        self,
        reader_id: str = "default",
        query: str = "",
        preset: str = "knowledge",
        limit: int | None = None,
        recent_limit: int = 5,
        namespace: str = "",
        workspace: str = "",
        include_warden_status: bool = False,
        session_id: str | None = None,
    ) -> str:
        """Read non-flagged startup context memories (recent + relevant)."""
        normalized_reader_id = _normalize_reader_id(reader_id)
        backend = self.get_backend()
        # CF-238: this folded the namespace into the workspace and then computed the version
        # with NO namespace, while `read_flagged_memories` keys on the raw workspace and
        # versions WITH the namespace. Both halves of the comparison diverged, so a pinned
        # client that passed `namespace` and no `workspace` could never clear the gate. The two
        # values are kept separate and passed identically on both sides.
        ws = workspace.strip() or None
        ns = namespace.strip() or None
        selection_key, _ = bootstrap_selection(ws)
        flagged_version = await backend.fetch_flagged_memory_bootstrap_version(
            workspace=ws, namespace=ns
        )
        if not _has_recent_flagged_bootstrap_read(
            normalized_reader_id,
            flagged_version,
            workspace=ws,
            namespace=ns,
        ):
            raise McpToolRefusal(
                "Context bootstrap required. "
                "Call read_flagged_memories("
                f"reader_id='{normalized_reader_id}', "
                f"workspace='{ws or ''}') first. "
                f"(current_flagged_version={flagged_version})",
                code="bootstrap_required",
            )
        if limit is not None and limit < 1:
            raise McpToolRefusal(f"Invalid limit {limit!r}: limit must be at least 1.")
        if recent_limit < 0:
            raise McpToolRefusal(
                f"Invalid recent_limit {recent_limit!r}: recent_limit must be at least 0."
            )
        relevant: dict[str, object] = {}
        query_text = (query or "").strip()
        relevant_rows: list[dict[str, object]] = []
        if query_text:
            try:
                relevant = await backend.recall(
                    query_text,
                    preset=preset,
                    limit=5 if limit is None else limit,
                    **({"limit_is_explicit": True} if limit is not None else {}),
                    include_session=True,
                    wait_for_pending=True,
                    **({"include_warden_status": True} if include_warden_status else {}),
                    namespace=namespace or None,
                )
            except InvalidQueryPresetError as exc:
                raise McpToolRefusal(str(exc)) from exc
            for scored in relevant.get("results", []):
                raw_row = await backend.fetch_memory_by_uuid(
                    str(scored.get("uuid") or ""), namespace=namespace or None
                )
                if raw_row is not None and bool(raw_row.get("user_flagged", False)):
                    continue
                relevant_rows.append(
                    {
                        "uuid": scored.get("uuid"),
                        "name": scored.get("name"),
                        "scope": scored.get("scope"),
                        "type": scored.get("memory_type"),
                        "content": scored.get("content"),
                        "similarity": (scored.get("breakdown") or {}).get("semantic_similarity"),
                        "stale_anchor_info": scored.get("stale_anchor_info"),
                        "status": scored.get("status"),
                        "artifact_status": scored.get("artifact_status"),
                        "superseded_by": scored.get("superseded_by"),
                        "provenance": scored.get("provenance"),
                    }
                )
        if recent_limit == 0:
            # #836: zero means "no recent lane". Skip the backend read entirely instead of
            # asking for an empty page -- the cap check below would still admit one row.
            recent_rows: list[dict[str, object]] = []
        else:
            recent_rows = await backend.fetch_recent_memories(
                limit=recent_limit * 3,
                namespace=namespace or None,
            )
        seen_uuids = {str(row.get("uuid") or "") for row in relevant_rows}
        non_flagged_recent: list[dict[str, object]] = []
        for row in recent_rows:
            uuid = str(row.get("uuid") or "")
            if (
                not uuid
                or bool(row.get("user_flagged", False))
                or uuid in seen_uuids
                or is_structural_memory_row(row)
            ):
                continue
            non_flagged_recent.append(row)
            if len(non_flagged_recent) >= recent_limit:
                break
        # Check for stale todos and include a warning if any exist
        stale_warning = ""
        try:
            todos = await backend.list_todos(status="open", limit=200, namespace=namespace or None)
            stale_count = sum(1 for t in todos if t.get("stale"))
            if stale_count:
                stale_warning = f"\n⚠️ {stale_count} open todo(s) are >30 days old. Run list_todos to review."
        except Exception:
            pass  # non-critical; don't block bootstrap

        operator_warnings = await session_start_warning_lines(backend)
        ns_note = None
        if not relevant_rows and not non_flagged_recent:
            # #671: an empty result under a namespace that holds nothing is not "no history".
            ns_note = await namespace_note(backend, namespace)
        # Noticing delivery runs last and entirely fail-open: nothing after a claim can raise.
        noticing_alerts: list[str] = []
        try:
            from menhir.config import MemorySettings
            from menhir.mcp.contracts import get_pinned_namespace
            from menhir.services.noticing_delivery import (
                DeliveryContext,
                deliver_contextual_alert_lines_async,
                resolve_delivery_session_id,
            )

            noticing_alerts = await deliver_contextual_alert_lines_async(
                DeliveryContext(
                    session_id=resolve_delivery_session_id(session_id),
                    surface="recall_context_memories",
                    namespace=namespace,
                    caller_pinned_namespace=get_pinned_namespace(),
                    workspace=workspace,
                    query=query_text,
                ),
                noticing_enabled=MemorySettings.from_env().noticing_enabled,
            )
        except Exception:
            noticing_alerts = []
        return self.render_recall_json(
            {
                "reader_id": normalized_reader_id,
                "bootstrap_selection": selection_key,
                "bootstrap_verified": True,
                **({"relevant_warden_status": relevant["warden_status"]}
                   if include_warden_status and relevant.get("warden_status") is not None else {}),
                **({"relevant_warden_notice": relevant["warden_notice"]}
                   if relevant.get("warden_notice") else {}),
                **({"relevant_note": relevant["note"]} if relevant.get("note") else {}),
                "flagged_version": flagged_version,
                "query": query_text or None,
                "preset": preset if query_text else None,
                "relevant_count": len(relevant_rows),
                "recent_count": len(non_flagged_recent),
                "relevant": [_compact_memory_item(row, tag="relevant") for row in relevant_rows],
                "recent": [_compact_memory_item(row, tag="recent") for row in non_flagged_recent],
                "stale_todo_warning": stale_warning or None,
                **({"operator_warnings": operator_warnings} if operator_warnings else {}),
                **({"noticing_alerts": noticing_alerts} if noticing_alerts else {}),
                **({"namespace_note": ns_note} if ns_note else {}),
            },
            log_context={"namespace": namespace or None, "limit": limit},
        )
