"""Episode queueing and turn-evidence recording.

Part of RuntimeProviderDataOpsMixin; composed by menhir.core.backend_runtime_data_ops.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.session import new_session
from menhir.domain.turn_evidence_payload import TurnEvidencePayload
from .backend_shared import _to_jsonable


class QueueMixin:
    """Episode queueing and turn-evidence recording."""

    async def queue_episode(
        self,
        text: str,
        *,
        user_id: str,
        session_id: str,
        source: str = "mcp",
        diff: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        occurred_at: str | None = None,
        turn_evidence_uuid: str | None = None,
        user_statement: str | None = None,
        role: str | None = None,
        idempotency_key: str | None = None,
        store_only: bool = False,
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
    ) -> dict[str, Any]:
        session = new_session(user_id, session_id=session_id)
        queue_kwargs: dict[str, Any] = {
            "diff": diff,
            "flagged": flagged,
            "namespace": namespace,
            "occurred_at": occurred_at,
            "turn_evidence_uuid": turn_evidence_uuid,
        }
        if (user_statement or "").strip():
            queue_kwargs["user_statement"] = user_statement
        if role is not None:
            queue_kwargs["role"] = role
        if idempotency_key is not None:
            queue_kwargs["idempotency_key"] = idempotency_key
        if bootstrap_scope is not None:
            queue_kwargs["bootstrap_scope"] = bootstrap_scope
        if store_only:
            queue_kwargs["store_only"] = True
        if applies_to is not None or project is not None or situation is not None or explicit:
            from menhir.domain.preference_input import preference_input
            from menhir.infrastructure.preference_scopes import resolve_preference

            if idempotency_key or store_only or flagged or bootstrap_scope or turn_evidence_uuid or role or diff:
                raise ValueError("Use a standalone preference write without other episode options.")
            preference = preference_input(applies_to, project, situation, explicit, user_statement)
            queue_kwargs["preference"] = await self._off_loop(
                resolve_preference, self.built.graph_adapter, preference
            )
        result = await self.built.ingest_service.queue_episode_for_enrichment(
            text, session, source, **queue_kwargs
        )
        response = _to_jsonable(result)
        if "preference" in queue_kwargs:
            from menhir.domain.preference_input import preference_receipt

            response["preference_receipt"] = preference_receipt(queue_kwargs["preference"])
        return response

    async def record_turn_evidence(
        self,
        text: str,
        *,
        role: str = "user",
        declarant: str | None = None,
        session_id: str | None = None,
        occurred_at: str | None = None,
        namespace: str | None = None,
        source_kind: str = "unknown",
        source_id: str | None = None,
        source_client: str | None = None,
        hook_version: str | None = None,
        cwd: str | None = None,
        transcript_path: str | None = None,
        triage_reason: list[str] | None = None,
        triage_version: str | None = None,
        metadata: dict[str, Any] | None = None,
        turn_key: str | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        # Same adapter call as POST /api/turn-evidence; the repository validates text and role.
        # Over /api/internal/backend the dispatch forces a pinned client's namespace first.
        payload = TurnEvidencePayload(
            text=text, role=role, declarant=declarant, session_id=session_id,
            occurred_at=occurred_at, namespace=namespace, source_kind=source_kind,
            source_id=source_id, source_client=source_client, hook_version=hook_version,
            cwd=cwd, transcript_path=transcript_path, triage_reason=triage_reason,
            triage_version=triage_version, metadata=metadata, turn_key=turn_key, prompt_id=prompt_id,
        )
        kwargs = dict(payload)
        kwargs["text"] = payload.text.strip()
        result = await self._off_loop(self.built.graph_adapter.record_turn_evidence, **kwargs)
        return _to_jsonable(result)
