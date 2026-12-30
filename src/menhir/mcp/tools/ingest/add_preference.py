"""Capture a scoped preference using the ordinary episode intake path."""

from __future__ import annotations

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.preference_input import preference_input
from menhir.mcp.contracts import ToolScope
from menhir.mcp.service_access import get_mcp_session
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.tools.ingest.add_memory import failed_write_reason, queue_refusal


class AddPreferenceTool(BaseTextTool):
    name = "add_preference"
    title = "Add Preference"
    description = (
        "Save a lasting preference or standing instruction and say where it applies. "
        "Use add_candidate for scanner suggestions awaiting approval."
    )
    writes_namespace = True
    write_refusal_prefix = "Cannot store preference"
    scope = ToolScope.NAMESPACED
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = True

    async def endpoint(
        self,
        text: str,
        applies_to: str,
        project: str | None = None,
        situation: str | None = None,
        user_statement: str | None = None,
        explicit: bool = False,
        namespace: str = "",
    ) -> str:
        """Keep one-time requests out of standing preferences.

        Args:
            text: One self-contained preference. Reuse the same wording for repeat observations.
            applies_to: general, project, situation or unknown. Use unknown when unsure.
            project: Indexed project name where observed. Empty or unmatched means unknown.
            situation: Condition for a situation preference, required only for that scope.
            user_statement: Verbatim user words if known. Omit when unavailable.
            explicit: True only when the quoted user specified the scope, including corrections.
                Otherwise Menhir infers scope from distinct indexed projects.
            namespace: Storage silo. Empty uses the pinned or default silo.
        """
        try:
            preference_input(applies_to, project, situation, explicit, user_statement)
        except ValueError as exc:
            raise McpToolRefusal(f"No preference stored. {exc}", code="invalid_argument") from exc
        session = get_mcp_session()
        try:
            result = await self.get_backend().queue_episode(
                text, user_id=session.user_id, session_id=session.session_id, source="mcp",
                namespace=namespace or None, applies_to=applies_to, project=project,
                situation=situation, explicit=explicit, user_statement=user_statement,
            )
        except (ValueError, ErasedWriteRefusedError) as exc:
            refusal = queue_refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
        if result.get("status") == "failed":
            raise McpToolRefusal(f"Failed to store preference: {failed_write_reason(result)}", code="write_failed")
        return (
            f"{result.get('warning') or 'Queued for enrichment.'} episode_id={result.get('episode_id')}, "
            f"namespace={namespace or 'default'}, {result['preference_receipt']}"
        )
