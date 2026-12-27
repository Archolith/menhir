"""Temporal and candidate delegates.

Part of BackendClientOpsMixin; composed by menhir.core.backend_client_ops.
"""

from __future__ import annotations

from typing import Any

class BackendTemporalCandidateMixin:
    """Temporal and candidate delegates."""

    async def create_temporal(
        self,
        *,
        content: str,
        target_date: str,
        source: str = "claude-code",
        name: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        turn_evidence_uuid: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "create_temporal",
            {
                "content": content,
                "target_date": target_date,
                "source": source,
                "name": name,
                "flagged": flagged,
                "bootstrap_scope": bootstrap_scope,
                "namespace": namespace,
                "turn_evidence_uuid": turn_evidence_uuid,
            },
        )

    async def list_temporal_in_window(
        self,
        *,
        window_days: int = 30,
        namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"window_days": window_days, "namespace": namespace}
        if limit is not None:
            payload["limit"] = limit
        return await self._request("list_temporal_in_window", payload)

    async def complete_temporal(self, uuid: str) -> bool:
        return bool(await self._request("complete_temporal", {"uuid": uuid}))

    async def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
        structured: object = None,
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
        user_statement: str | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        from menhir.domain.structured_candidate import coerce_structured_candidate

        parsed = coerce_structured_candidate(structured)
        fields = {}
        if applies_to is not None or project is not None or situation is not None or explicit or user_statement:
            fields.update(applies_to=applies_to, project=project, situation=situation,
                          explicit=explicit, user_statement=user_statement)
        if source_projects is not None:
            fields["source_projects"] = source_projects
        if update_only:
            fields["update_only"] = True
        if expected_revision is not None:
            if not update_only or not isinstance(expected_revision, str) or not expected_revision.strip():
                raise ValueError("expected_revision requires a pending refresh and a nonempty token")
            fields["expected_revision"] = expected_revision
        return await self._request(
            "create_candidate",
            {
                "content": content,
                "source": source,
                "cluster_id": cluster_id,
                "label": label,
                "kind": kind,
                "candidate_type": candidate_type,
                "type": type,
                "evidence_strength": evidence_strength,
                "distinct_sessions": distinct_sessions,
                "first_seen": first_seen,
                "last_seen": last_seen,
                "notes": notes,
                "source_confidence": source_confidence,
                "namespace": namespace,
                "structured": parsed.to_json() if parsed is not None else None,
                **fields,
            },
        )

    async def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        # `namespace` is sent only when set: a server that predates the parameter still answers
        # an unscoped call, and a pinned caller gets its silo forced server-side either way.
        payload: dict[str, Any] = {"source": source, "limit": limit}
        if namespace:
            payload["namespace"] = namespace
        return await self._request("list_candidates", payload)

    async def host_repository(
        self, remote_url: str, *, hosted_by: str = ""
    ) -> dict[str, Any]:
        return await self._request(
            "host_repository",
            {"remote_url": remote_url, "hosted_by": hosted_by},
        )

    async def apply_project_observation(
        self,
        observation: dict[str, Any],
        *,
        host_label: str,
        root_path: str,
        name: str,
        scan_started_at: int,
        principal: str,
        upload_id: str,
    ) -> dict[str, Any]:
        return await self._request(
            "apply_project_observation",
            {
                "observation": observation,
                "host_label": host_label,
                "root_path": root_path,
                "name": name,
                "scan_started_at": scan_started_at,
                "principal": principal,
                "upload_id": upload_id,
            },
        )

    async def unhost_repository(self, remote_url: str) -> dict[str, Any]:
        return await self._request("unhost_repository", {"remote_url": remote_url})

    async def list_hosted_repositories(
        self, *, include_unhosted: bool = False
    ) -> list[dict[str, Any]]:
        return await self._request(
            "list_hosted_repositories",
            {"include_unhosted": include_unhosted},
        )

    @staticmethod
    def _candidate_payload(uuid: str, namespace: str | None) -> dict[str, Any]:
        # Sent only when set, like list_candidates: an older server still answers.
        payload: dict[str, Any] = {"uuid": uuid}
        if namespace:
            payload["namespace"] = namespace
        return payload

    async def fetch_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return await self._request("fetch_candidate", self._candidate_payload(uuid, namespace))

    async def promote_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        return bool(
            await self._request("promote_candidate", self._candidate_payload(uuid, namespace))
        )

    async def reject_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        result = await self._request("reject_candidate", self._candidate_payload(uuid, namespace))
        if isinstance(result, bool):  # a server older than the status dict
            return {"status": "rejected" if result else "not_found", "uuid": uuid}
        return result

    async def approve_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        return await self._request("approve_candidate", self._candidate_payload(uuid, namespace))

    async def decide_merge_proposal(
        self,
        keep_uuid: str,
        merge_uuid: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        # Namespace sent only when set, like the candidate ops: an older server still answers an
        # unscoped call. A pinned client has its silo forced onto the operation server-side.
        payload: dict[str, Any] = {
            "keep_uuid": keep_uuid,
            "merge_uuid": merge_uuid,
            "decision": decision,
        }
        if namespace:
            payload["namespace"] = namespace
        return await self._request("decide_merge_proposal", payload)

    async def decide_split_suggestion(
        self,
        entity_uuid: str,
        conflict_key: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        # Namespace sent only when set, like the candidate ops: an older server still answers an
        # unscoped call. A pinned client has its silo forced onto the operation server-side.
        payload: dict[str, Any] = {
            "entity_uuid": entity_uuid,
            "conflict_key": conflict_key,
            "decision": decision,
        }
        if namespace:
            payload["namespace"] = namespace
        return await self._request("decide_split_suggestion", payload)

    async def request_entity_split(
        self,
        entity_uuid: str,
        *,
        episode_uuids: list[str],
        new_name: str,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        # Namespace sent only when set, like the candidate ops: an older server still answers an
        # unscoped call. A pinned client has its silo forced onto the operation server-side.
        payload: dict[str, Any] = {
            "entity_uuid": entity_uuid,
            "episode_uuids": episode_uuids,
            "new_name": new_name,
            "execute": execute,
        }
        if namespace:
            payload["namespace"] = namespace
        return await self._request("request_entity_split", payload)

    async def request_entity_split_undo(
        self,
        split_op_id: str,
        *,
        entity_uuid: str | None = None,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        # Namespace and entity_uuid sent only when set, matching the candidate ops' convention.
        payload: dict[str, Any] = {"split_op_id": split_op_id, "execute": execute}
        if entity_uuid:
            payload["entity_uuid"] = entity_uuid
        if namespace:
            payload["namespace"] = namespace
        return await self._request("request_entity_split_undo", payload)
