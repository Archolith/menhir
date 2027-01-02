"""Shared fakes for the mention-form candidate approval offline tests (spec ``spec-e3c2.md``).

``MentionAdapter`` is a stateful fake of the graph adapter's candidate-approval surface: ``approval``
is the candidate's current approval read, mutated by the claim / bind / fail / reject statements so
a re-read sees the new state. Every call records the thread it ran on (the tests assert none ran on
the event-loop thread). ``FakeIngest`` records ``queue_episode_for_enrichment`` and replays the same
episode for the same idempotency key. ``FakeErasure`` records ``erase_memory``.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

CANDIDATE = "cand-m1"
SUBJECT = "ent-m1"
EPISODE = "ep-m1"
TWIN = "ep-twin-m1"
STARTED_AT = (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def mention_payload(relation: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mention": "my brother",
        "kind": "Person",
        "rows": [
            {
                "attribute": "seats", "value_kind": "count", "unit": "", "operation": "absolute",
                "scope": "", "value": 6, "at": None, "quote": "Apollo Service seats 6",
            }
        ],
    }
    if relation is not None:
        payload["relation"] = relation
    return payload


def approval_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "uuid": CANDIDATE, "scope": "CANDIDATE", "structured": mention_payload(),
        "approval_state": "pending", "namespace": "ns-b", "approval_attempts": 0,
        "approval_episode_uuid": None, "approval_episode_uuids": None,
        "approval_reject_token": None,
    }
    state.update(overrides)
    return state


def entity_row(uuid: str = SUBJECT, name: str = "my brother", kind: str = "Person") -> dict[str, Any]:
    return {"uuid": uuid, "name": name, "labels": ["Entity"], "entity_kind": kind, "surfaces": []}


def processing(state: str = "READY", **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": EPISODE, "processing_state": state, "resolved_episode_uuid": TWIN,
        "erased_or_marked": False, "retry_parked_reason": None, "retry_parked_for": None,
        "failed_at": "2026-01-01T00:00:05+00:00",
    }
    row.update(extra)
    return row


@dataclass
class MentionAdapter:
    approval: dict[str, Any] | None = field(default_factory=approval_state)
    # claim_candidate_ingest: the fields it returns (merged into ``approval``); None = lost claim.
    claim_result: dict[str, Any] | None = field(
        default_factory=lambda: {
            "approval_state": "ingesting", "approval_token": "tok-1", "approval_tier": "user",
            "approval_started_at": STARTED_AT, "approval_attempts": 1,
            "approval_subject_uuid": None, "approval_erasure_epoch": 5, "namespace": "ns-b",
        }
    )
    # find_episode_by_ingest_key: the episode an attempt committed whatever its enqueue reported.
    committed_episode: str | None = None
    write_raises: Exception | None = None
    episodes: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    mention_rows: list[dict[str, Any]] = field(default_factory=list)
    bind_result: dict[str, Any] | None = field(
        default_factory=lambda: {
            "approval_state": "binding", "approval_token": "tok-1",
            "approval_subject_uuid": SUBJECT, "approval_erasure_epoch": 3,
            "approval_tier": "user", "approval_started_at": STARTED_AT, "namespace": "ns-b",
        }
    )
    set_episode_ok: bool = True
    write_result: dict[str, Any] = field(
        default_factory=lambda: {"status": "written", "assertion_ids": ["a-1"]}
    )
    begin_result: dict[str, Any] | None = None
    reject_ok: bool = True
    scalar_history_enabled: bool = False
    rereads: list[dict[str, Any] | None] = field(default_factory=list)
    reads: int = 0
    calls: list[str] = field(default_factory=list)
    threads: list[tuple[str, int]] = field(default_factory=list)
    kw: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        return []

    def _rec(self, name: str, **kwargs: Any) -> None:
        self.calls.append(name)
        self.threads.append((name, threading.get_ident()))
        self.kw.setdefault(name, []).append(kwargs)

    def fetch_candidate(self, uuid: str, **scope: Any) -> dict[str, Any] | None:
        self._rec("fetch_candidate")
        if self.approval is None or self.approval.get("approval_state") == "done":
            return None
        return {"uuid": uuid, "structured": self.approval.get("structured"), "cluster_id": "P1"}

    def read_candidate_approval(self, *, uuid: str, namespace: str | None) -> dict[str, Any] | None:
        self._rec("read_candidate_approval", namespace=namespace)
        self.reads += 1
        if self.reads > 1 and self.rereads:
            return self.rereads.pop(0)
        return self.approval

    def claim_candidate_ingest(self, **kwargs: Any) -> dict[str, Any] | None:
        self._rec("claim_candidate_ingest", **kwargs)
        current = (self.approval or {}).get("approval_state") or "pending"
        if self.claim_result is None or current not in kwargs.get("allowed_from", ("pending", "failed")):
            return None
        stored = (self.approval or {}).get("approval_episode_uuid")
        kept = stored if stored and stored == kwargs.get("keep_episode_uuid") else None
        claimed = {"approval_episode_uuid": kept, **self.claim_result}
        self.approval = {**(self.approval or {}), **claimed}
        return claimed

    def find_episode_by_ingest_key(self, ingest_key: str) -> dict[str, Any] | None:
        self._rec("find_episode_by_ingest_key", ingest_key=ingest_key)
        return {"uuid": self.committed_episode} if self.committed_episode else None

    def set_candidate_episode(self, **kwargs: Any) -> bool:
        self._rec("set_candidate_episode", **kwargs)
        if self.set_episode_ok and self.approval is not None:
            self.approval = {**self.approval, "approval_episode_uuid": kwargs["episode_uuid"]}
        return self.set_episode_ok

    def fetch_episode_processing(self, episode_uuid: str) -> dict[str, Any] | None:
        self._rec("fetch_episode_processing", episode_uuid=episode_uuid)
        return self.episodes.get(episode_uuid)

    def fetch_mention_candidates(self, **kwargs: Any) -> list[dict[str, Any]]:
        self._rec("fetch_mention_candidates", **kwargs)
        return list(self.mention_rows)

    def bind_candidate_subject(self, **kwargs: Any) -> dict[str, Any] | None:
        self._rec("bind_candidate_subject", **kwargs)
        if self.bind_result is not None and self.approval is not None:
            self.approval = {**self.approval, **self.bind_result}
        return self.bind_result

    def fail_candidate_approval(self, **kwargs: Any) -> bool:
        self._rec("fail_candidate_approval", **kwargs)
        if self.approval is not None:
            self.approval = {
                **self.approval, "approval_state": "failed", "approval_error": kwargs["code"]
            }
        return True

    def fetch_profile_entity(self, *, node_uuid: str, namespace: str | None) -> dict[str, Any]:
        self._rec("fetch_profile_entity", namespace=namespace)
        return {"name": "Sam"}

    def write_approved_candidate(self, **kwargs: Any) -> dict[str, Any]:
        self._rec("write_approved_candidate", **kwargs)
        if self.write_raises is not None:
            raise self.write_raises
        return self.write_result

    def pending_candidate_assertion_ids(self, **kwargs: Any) -> list[str]:
        self._rec("pending_candidate_assertion_ids")
        return []

    def scalar_state_service(self) -> Any:
        self._rec("scalar_state_service")
        return SimpleNamespace(rebuild_scalar_projections=lambda *a, **k: {"complete": True})

    def mark_projection_complete(self, ids: list[str]) -> int:
        self._rec("mark_projection_complete")
        return len(ids)

    def begin_candidate_reject(self, **kwargs: Any) -> dict[str, Any] | None:
        self._rec("begin_candidate_reject", **kwargs)
        if self.begin_result is None or self.approval is None:
            return None
        token = kwargs.get("token") or f"tok-reject-{len(self.kw['begin_candidate_reject'])}"
        self.approval = {
            **self.approval, "approval_state": "rejecting", "approval_reject_token": token
        }
        return {**self.begin_result, "approval_reject_token": token}

    def abort_candidate_reject(self, **kwargs: Any) -> bool:
        self._rec("abort_candidate_reject", **kwargs)
        if self.approval is None:
            return False
        token = kwargs.get("token")
        if token is not None and self.approval.get("approval_reject_token") != token:
            return False
        self.approval = {
            **self.approval, "approval_state": "failed", "approval_error": kwargs["code"]
        }
        return True

    def reject_candidate(self, uuid: str, **kwargs: Any) -> bool:
        self._rec("reject_candidate", **kwargs)
        if not self.reject_ok or self.approval is None:
            return False
        # A structured candidate that owns an episode is deletable only from 'rejecting' under the
        # claim token; a plain one is always deletable.
        owns_episode = bool(
            self.approval.get("approval_episode_uuid")
            or self.approval.get("approval_episode_uuids")
        )
        if self.approval.get("structured") and owns_episode:
            token = kwargs.get("reject_token")
            if self.approval.get("approval_state") != "rejecting" or not token:
                return False
            if self.approval.get("approval_reject_token") != token:
                return False
        self.approval = None
        return True

class FakeIngest:
    """Records ``queue_episode_for_enrichment``; the same idempotency key replays the same episode."""

    def __init__(
        self, *, enabled: bool = True, raises: bool | Exception = False, status: str = "queued",
        episode: str = EPISODE,
    ) -> None:
        self.enabled = enabled
        self.raises = raises
        self.status = status
        self.episode = episode
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.threads: list[int] = []
        self._by_key: dict[str, str] = {}

    def enrichment_enabled(self) -> bool:
        return self.enabled

    async def queue_episode_for_enrichment(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        self.threads.append(threading.get_ident())
        if isinstance(self.raises, Exception):
            raise self.raises
        if self.raises:
            raise RuntimeError("enqueue down")
        key = str(kwargs.get("idempotency_key"))
        episode = self._by_key.setdefault(key, self.episode if not self._by_key else f"{self.episode}-{len(self._by_key)}")
        return SimpleNamespace(status=self.status, episode_id=episode)


class FakeErasure:
    """Records ``erase_memory`` (and its thread); ``reason`` is what it reports."""

    def __init__(self, reason: str = "erased") -> None:
        self.reason = reason
        self.calls: list[tuple[str, str | None]] = []
        self.include_owner: list[bool] = []
        self.threads: list[int] = []
        #: Optional hook run during each erase (to model another actor acting mid-erase).
        self.on_erase: Any = None

    def erase_memory(
        self,
        node_uuid: str,
        *,
        caller_namespace: str | None = None,
        include_owner: bool = True,
    ) -> dict[str, Any]:
        self.calls.append((node_uuid, caller_namespace))
        self.include_owner.append(include_owner)
        if self.on_erase is not None:
            self.on_erase()
        self.threads.append(threading.get_ident())
        return {"reason": self.reason, "subjects": 1}
