"""Queueing and memory flag/delete delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendQueueMemoryMixin:
    """Queueing and memory flag/delete delegates."""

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
        params: dict[str, Any] = {
            "text": text,
            "user_id": user_id,
            "session_id": session_id,
            "source": source,
            "diff": diff,
            "flagged": flagged,
            "bootstrap_scope": bootstrap_scope,
            "namespace": namespace,
            "occurred_at": occurred_at,
            "turn_evidence_uuid": turn_evidence_uuid,
        }
        # Sent only when set, so a bridge talking to an older backend keeps working without it.
        if (user_statement or "").strip():
            params["user_statement"] = user_statement
        if role is not None:
            params["role"] = role
        if idempotency_key is not None:
            params["idempotency_key"] = idempotency_key
        if store_only:
            params["store_only"] = True
        if applies_to is not None or project is not None or situation is not None or explicit:
            params.update(applies_to=applies_to, project=project, situation=situation, explicit=explicit)
        return await self._request("queue_episode", params)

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
        return await self._request(
            "record_turn_evidence",
            {
                "text": text,
                "role": role,
                "declarant": declarant,
                "session_id": session_id,
                "occurred_at": occurred_at,
                "namespace": namespace,
                "source_kind": source_kind,
                "source_id": source_id,
                "source_client": source_client,
                "hook_version": hook_version,
                "cwd": cwd,
                "transcript_path": transcript_path,
                "triage_reason": triage_reason,
                "triage_version": triage_version,
                "metadata": metadata,
                "turn_key": turn_key,
                "prompt_id": prompt_id,
            },
        )

    async def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        payload: dict[str, Any] = {"node_uuid": node_uuid, "bootstrap_scope": bootstrap_scope}
        # Sent only when set, so an unprioritized flag still works against an older server.
        if pin_priority is not None:
            payload["pin_priority"] = pin_priority
        return bool(await self._request("flag_memory", payload))

    async def unflag_memory(self, node_uuid: str) -> bool:
        return bool(await self._request("unflag_memory", {"node_uuid": node_uuid}))

    async def promote_memory(self, node_uuid: str) -> bool:
        return bool(await self._request("promote_memory", {"node_uuid": node_uuid}))

    async def retire_memory(self, node_uuid: str, reason: str = "") -> dict[str, Any]:
        return dict(
            await self._request("retire_memory", {"node_uuid": node_uuid, "reason": reason}) or {}
        )

    async def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        return dict(await self._request("restore_memory", {"node_uuid": node_uuid}) or {})

    async def delete_memory(self, node_uuid: str) -> bool:
        return bool(await self._request("delete_memory", {"node_uuid": node_uuid}))

    async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict:
        payload: dict[str, Any] = {"node_uuid": node_uuid}
        if namespace is not None:
            payload["namespace"] = namespace
        return dict(await self._request("erase_memory", payload) or {})

    async def delete_namespace(
        self,
        namespace: str,
        *,
        max_nodes: int = 200,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return await self._request(
            "delete_namespace",
            {
                "namespace": namespace,
                "max_nodes": max_nodes,
                "force": force,
                "dry_run": dry_run,
            },
        )

    async def fetch_namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "fetch_namespace_build_counts",
            {
                "namespace": namespace,
                "submitted_epoch_millis": submitted_epoch_millis,
                "sections": sections,
            },
        )

    async def list_failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        return list(
            await self._request("list_failed_evidence_projections", {"namespace": namespace}) or []
        )

    async def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        return await self._request("promote_namespace_scope", {"namespace": namespace})

    async def reset_namespace(self, namespace: str, *, force: bool = False) -> dict[str, Any]:
        return await self._request("reset_namespace", {"namespace": namespace, "force": force})

    async def enqueue_pending_episode(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> bool:
        body: dict[str, Any] = {"episode_uuid": episode_uuid}
        if namespace is not None:
            body["namespace"] = namespace
        return bool(await self._request("enqueue_pending_episode", body))
