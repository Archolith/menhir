"""MCP tool: rate_recall — self-reported usefulness feedback for a prior recall."""

from __future__ import annotations

import asyncio
from typing import Literal

from menhir.infrastructure.telemetry.async_writer import TelemetryDrainTimeout

from menhir.mcp.feedback import SCORE_SCALE, is_valid_score, receipt_feedback_enabled, score_value
from menhir.mcp.service_access import get_request_session
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.contracts import ToolScope

RecallScore = Literal["useful", "partial", "noise", "unused"]

_RATE_RECALL_DOC = """Report how useful a prior recall/context result was.

    This is an operational quality signal for the usage dashboard. It is
    self-reported (agent_inference grade) and never affects memory heat,
    promotion, or ranking — so rate honestly without worrying about
    reinforcing a memory.

    Call this shortly after acting on a recall_memories / recall_context_memories
    / read_flagged_memories / build_context result.

    Rate on what you ACTUALLY USED — what changed your answer or action — not on
    whether the results looked plausible. A plausible-looking result you did not
    use is "unused" or "noise", not "useful".

    Args:
        score: One of:
            - "useful": you used specific content from the result — cited a fact,
              reused a prior decision, avoided re-asking/re-deriving, or it directly
              answered the question.
            - "partial": it confirmed or narrowed your direction, but you still
              needed other sources; only some items were relevant.
            - "noise": irrelevant, stale, or wrong — you ignored it or it pointed
              you the wrong way.
            - "unused": you did not consult it (speculative/precautionary recall, or
              you already had the answer in context).
        recall_id: The recall_id token from a recall issued to this session.
            If omitted, rate this session's most recent unrated recall.
            Surrounding whitespace is ignored; a blank token is not accepted.
        reason: Optional compatibility note. It is accepted but deliberately NOT persisted;
            usefulness telemetry stores only the structured score so a session-wide receipt
            does not become an unerasable free-text sidecar copy.

    Returns:
        Confirmation of the rated recall, or an error if no matching recall exists.
    """


async def rate_recall(
    score: RecallScore,
    recall_id: str | None = None,
    reason: str | None = None,
) -> str:
    return await RateRecallTool().execute(score=score, recall_id=recall_id, reason=reason)


rate_recall.__doc__ = _RATE_RECALL_DOC


class RateRecallTool(BaseJsonTool):
    name = "rate_recall"
    # GLOBAL, not OBJECT. `recall_id` is a telemetry receipt token, not a graph object -- this
    # writes a usefulness score to the sidecar and touches no tenant memory, so there is no
    # object to check ownership of and no namespace to inject.
    #
    # For explicit and implicit ratings, the store uses only the issuing session
    # as receipt authority. A shared client ID is deliberately not a fallback.
    scope = ToolScope.GLOBAL
    required_tier = "agent"
    description = "Report how useful a prior recall result was (operational signal only)."
    title = "Rate Recall Usefulness"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = False

    async def endpoint(
        self,
        score: RecallScore,
        recall_id: str | None = None,
        reason: str | None = None,
    ) -> str:
        if not receipt_feedback_enabled():
            raise McpToolRefusal("Recall ratings are unavailable without a session-bound transport.")
        if not isinstance(score, str):
            raise McpToolRefusal(f"Invalid score: use one of {', '.join(SCORE_SCALE)}.")
        label = score.strip().lower()
        if not is_valid_score(label):
            raise McpToolRefusal(
                f"Invalid score '{score}'. Use one of: {', '.join(SCORE_SCALE)}."
            )

        token = None
        if recall_id is not None:
            if not isinstance(recall_id, str) or not (token := recall_id.strip()):
                raise McpToolRefusal(
                    "Invalid recall_id: use a recall receipt token or omit recall_id "
                    "to rate the most recent unrated recall in this session."
                )

        session = get_request_session()
        session_id = session.session_id if session and session.session_id else ""
        client_id = session.client_id if session and session.client_id else ""

        from menhir.mcp.telemetry import telemetry_store

        try:
            rated = await asyncio.to_thread(
                telemetry_store.record_recall_feedback,
                score_label=label,
                score_value=score_value(label),
                token=token,
                session_id=session_id,
                client_id=client_id,
                # CF-165 closure: a receipt can cover a global/workspace recall and there is no
                # sound session->namespace mapping. Persist the structured score, not arbitrary prose.
                reason=None,
            )
        except TelemetryDrainTimeout as exc:
            raise McpToolRefusal(
                "Recall feedback storage is busy. Retry the rating shortly.",
                code="unavailable",
            ) from exc
        if rated is None:
            hint = (
                f"no recall found for recall_id '{token}'"
                if token
                else "no unrated recall found for this session"
            )
            raise McpToolRefusal(hint, code="not_found")

        return self.render_json(
            {
                "ok": True,
                "tool": self.operation,
                "rated": {
                    "recall_id": rated["token"],
                    "operation": rated["operation"],
                    "score": label,
                    "score_value": score_value(label),
                },
            }
        )

    endpoint.__doc__ = _RATE_RECALL_DOC
