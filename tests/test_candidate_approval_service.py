"""Offline tests for the structured-candidate approval saga's service outcomes.

Spec ``spec-e3c1.md`` ("Service outcomes"). One stateful fake adapter drives the whole state
machine; every fake method records the thread it ran on, so the tests also pin that no graph call
of the structured path runs on the event-loop thread (``FENCE_LOCK_ON_EVENT_LOOP``).
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any

import pytest

from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.candidate_service import CandidateService
from tests._erasure_fence_fakes import NoErase

CANDIDATE_UUID = "cand-1"
SUBJECT_UUID = "ent-1"
NAMESPACE = "tenant-a"
STORED_TIER = "user"
STORED_STARTED_AT = "2026-01-01T00:00:00+00:00"
STORED_EPOCH = 7
CLAIMED_TOKEN = "tok-claimed"
RESUMED_TOKEN = "tok-resumed"


def _structured(entity_uuid: str | None = SUBJECT_UUID) -> dict[str, Any]:
    """A minimal valid structured payload: the entity_uuid form, or the mention form."""
    if entity_uuid is None:
        return {
            "mention": "my brother",
            "kind": "Person",
            "rows": [
                {
                    "attribute": "seats",
                    "value_kind": "count",
                    "unit": "",
                    "operation": "absolute",
                    "scope": "",
                    "value": 6,
                    "at": None,
                    "quote": "Apollo Service seats 6",
                }
            ],
        }
    return {
        "entity_uuid": entity_uuid,
        "rows": [
            {
                "attribute": "seats",
                "value_kind": "count",
                "unit": "",
                "operation": "absolute",
                "scope": "",
                "value": 6,
                "at": None,
                "quote": "Apollo Service seats 6",
            }
        ],
    }


def _state(**overrides: Any) -> dict[str, Any]:
    """An approval read of a structured candidate, as ``read_candidate_approval`` returns it."""
    state: dict[str, Any] = {
        "uuid": CANDIDATE_UUID,
        "scope": "CANDIDATE",
        "structured": _structured(),
        "approval_state": "pending",
    }
    state.update(overrides)
    return state


@dataclass
class _FakeScalarState:
    """The ``scalar_state_service()`` seam: records the rebuild and can be made to raise.

    ``result`` is what the rebuild reports; ``error`` makes it raise instead.
    """

    adapter: _FakeAdapter
    raise_error: bool = False
    result: Any = field(default_factory=lambda: {"complete": True})
    error: BaseException | None = None

    def rebuild_scalar_projections(
        self, subject: str, *, namespace: str | None = None, history_enabled: bool = False
    ) -> Any:
        self.adapter.record("rebuild_scalar_projections")
        self.adapter.rebuilds.append((subject, namespace))
        self.adapter.history_flags.append(history_enabled)
        if self.error is not None:
            raise self.error
        if self.raise_error:
            raise RuntimeError("fold down")
        return self.result


@dataclass
class _FakeAdapter(NoErase):
    """A stateful fake of the graph adapter's candidate-approval surface.

    ``candidate`` is what ``fetch_candidate`` returns (None for a structured candidate that is
    already ``done``, which reads as missing). ``approval`` is the current approval read, mutated
    by ``claim_candidate_approval`` / ``fail_candidate_approval`` so a re-read sees the new state.
    ``rereads`` is the queue of answers for the re-reads after a lost claim or a ``not_written``
    write; when empty the current ``approval`` is returned.
    """

    candidate: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    rereads: list[dict[str, Any] | None] = field(default_factory=list)
    reads: int = 0
    claim_result: dict[str, Any] | None = None
    write_result: dict[str, Any] = field(default_factory=lambda: {"status": "not_written"})
    profile: dict[str, Any] | None = field(default_factory=lambda: {"name": "Sam"})
    pending_ids: list[str] = field(default_factory=list)
    rebuild_raises: bool = False
    rebuild_result: Any = field(default_factory=lambda: {"complete": True})
    rebuild_error: BaseException | None = None
    scalar_history_enabled: bool = False
    promote_result: bool = True
    reject_result: bool = True

    calls: list[str] = field(default_factory=list)
    threads: list[tuple[str, int]] = field(default_factory=list)
    claim_kwargs: list[dict[str, Any]] = field(default_factory=list)
    fail_kwargs: list[dict[str, Any]] = field(default_factory=list)
    writes: list[dict[str, Any]] = field(default_factory=list)
    rebuilds: list[tuple[str, str | None]] = field(default_factory=list)
    marked: list[list[str]] = field(default_factory=list)
    history_flags: list[bool] = field(default_factory=list)

    def record(self, name: str) -> None:
        self.calls.append(name)
        self.threads.append((name, threading.get_ident()))

    def fetch_candidate(self, uuid: str, **scope: Any) -> dict[str, Any] | None:
        self.record("fetch_candidate")
        return self.candidate

    def read_candidate_approval(self, *, uuid: str, namespace: str | None) -> dict[str, Any] | None:
        self.record("read_candidate_approval")
        self.reads += 1
        # The first read is the state read; ``rereads`` answers the reads after it.
        if self.reads > 1 and self.rereads:
            return self.rereads.pop(0)
        return self.approval

    def claim_candidate_approval(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
    ) -> dict[str, Any] | None:
        self.record("claim_candidate_approval")
        self.claim_kwargs.append(
            {
                "uuid": uuid,
                "namespace": namespace,
                "subject_uuid": subject_uuid,
                "token": token,
                "tier": tier,
                "started_at": started_at,
            }
        )
        if self.claim_result is None:
            return None
        if self.approval is not None:
            self.approval = {**self.approval, **self.claim_result}
        return self.claim_result

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        self.record("fail_candidate_approval")
        self.fail_kwargs.append(
            {"uuid": uuid, "namespace": namespace, "token": token, "code": code}
        )
        if self.approval is not None:
            self.approval = {**self.approval, "approval_state": "failed", "approval_error": code}
        return True

    def write_approved_candidate(
        self,
        *,
        candidate_uuid: str,
        approval_token: str,
        namespace: str | None,
        subject_uuid: str,
        write: Any,
        read_epoch: Any,
    ) -> dict[str, Any]:
        self.record("write_approved_candidate")
        self.writes.append(
            {
                "candidate_uuid": candidate_uuid,
                "approval_token": approval_token,
                "namespace": namespace,
                "subject_uuid": subject_uuid,
                "write": write,
                "read_epoch": read_epoch,
            }
        )
        return self.write_result

    def fetch_profile_entity(
        self, *, node_uuid: str, namespace: str | None
    ) -> dict[str, Any] | None:
        self.record("fetch_profile_entity")
        return self.profile

    def pending_candidate_assertion_ids(self, *, uuid: str, namespace: str | None) -> list[str]:
        self.record("pending_candidate_assertion_ids")
        return list(self.pending_ids)

    def scalar_state_service(self) -> _FakeScalarState:
        self.record("scalar_state_service")
        return _FakeScalarState(
            adapter=self, raise_error=self.rebuild_raises,
            result=self.rebuild_result, error=self.rebuild_error,
        )

    def mark_projection_complete(self, ids: list[str]) -> int:
        self.record("mark_projection_complete")
        self.marked.append(list(ids))
        return len(ids)

    def promote_candidate(self, uuid: str, **kwargs: Any) -> bool:
        self.record("promote_candidate")
        return self.promote_result

    def reject_candidate(self, uuid: str, **kwargs: Any) -> bool:
        self.record("reject_candidate")
        return self.reject_result


@dataclass
class _FakeLifecycle:
    """Stub LifecycleService exposing only the contradiction-check seam."""

    conflicts: int = 0
    batches: list[list[dict[str, Any]]] = field(default_factory=list)

    async def _check_contradictions_batch(self, candidates: list[dict[str, Any]], **_kw: Any) -> int:
        self.batches.append(candidates)
        return self.conflicts


def _service(adapter: _FakeAdapter, lifecycle: _FakeLifecycle | None = None) -> CandidateService:
    return CandidateService(
        graph_adapter=adapter,  # type: ignore[arg-type]
        lifecycle_service=lifecycle or _FakeLifecycle(),  # type: ignore[arg-type]
    )


def _approve(adapter: _FakeAdapter, **kwargs: Any) -> dict[str, Any]:
    """Run ``approve`` on a fresh event loop and assert no fake call ran on its thread."""
    loop_thread = threading.get_ident()
    result = asyncio.run(_service(adapter).approve(CANDIDATE_UUID, **kwargs))
    assert adapter.threads, "the fake adapter was never called"
    on_loop = [name for name, ident in adapter.threads if ident == loop_thread]
    assert on_loop == [], f"graph calls ran on the event-loop thread: {on_loop}"
    return result


def _claiming_adapter(**overrides: Any) -> _FakeAdapter:
    """A pending structured candidate whose claim succeeds with the stored fields."""
    claimed = {
        "approval_state": "binding",
        "approval_token": CLAIMED_TOKEN,
        "approval_subject_uuid": SUBJECT_UUID,
        "approval_tier": STORED_TIER,
        "approval_started_at": STORED_STARTED_AT,
        "approval_erasure_epoch": STORED_EPOCH,
    }
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(),
        claim_result=claimed,
        write_result={"status": "written", "assertion_ids": ["a-1", "a-2"]},
    )
    for key, value in overrides.items():
        setattr(adapter, key, value)
    return adapter


# --------------------------------------------------------------------------- plain and missing


@pytest.mark.unit
def test_a_plain_candidate_keeps_the_promote_path_and_never_claims() -> None:
    adapter = _FakeAdapter(
        candidate={"uuid": CANDIDATE_UUID, "content": "x", "name": "n", "cluster_id": "P1"}
    )
    result = _approve(adapter)

    assert result["status"] == "approved"
    assert result["scope"] == "PERSISTENT"
    assert "promote_candidate" in adapter.calls
    assert "claim_candidate_approval" not in adapter.calls
    assert "write_approved_candidate" not in adapter.calls


@pytest.mark.unit
def test_a_missing_candidate_is_not_found_and_writes_nothing() -> None:
    adapter = _FakeAdapter(candidate=None, approval=None)
    result = _approve(adapter)

    assert result == {"status": "not_found", "uuid": CANDIDATE_UUID}
    assert "promote_candidate" not in adapter.calls
    assert "claim_candidate_approval" not in adapter.calls
    assert "write_approved_candidate" not in adapter.calls


# --------------------------------------------------------------------------- mention form


@pytest.mark.unit
def test_the_mention_form_without_an_ingest_service_is_unsupported_and_never_claims() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(structured=_structured(entity_uuid=None)),
    )
    result = _approve(adapter)

    assert result["status"] == "unsupported"
    assert result["reason"] == "ingest_unavailable"
    assert "claim_candidate_approval" not in adapter.calls
    assert "write_approved_candidate" not in adapter.calls


# --------------------------------------------------------------------------- pending -> approved


@pytest.mark.unit
def test_a_pending_candidate_claims_writes_and_projects() -> None:
    adapter = _claiming_adapter()
    result = _approve(adapter, namespace=NAMESPACE, evidence_tier="user")

    assert result["status"] == "approved"
    assert result["uuid"] == CANDIDATE_UUID
    assert result["subject_uuid"] == SUBJECT_UUID
    assert result["assertion_ids"] == ["a-1", "a-2"]
    assert adapter.calls == [
        "fetch_candidate",
        "read_candidate_approval",
        "claim_candidate_approval",
        "fetch_profile_entity",
        "write_approved_candidate",
        "scalar_state_service",
        "rebuild_scalar_projections",
        "mark_projection_complete",
    ]
    assert adapter.rebuilds == [(SUBJECT_UUID, NAMESPACE)]
    assert adapter.marked == [["a-1", "a-2"]]


@pytest.mark.unit
def test_the_write_is_built_from_the_stored_tier_started_at_and_epoch() -> None:
    adapter = _claiming_adapter()
    _approve(adapter, namespace=NAMESPACE, evidence_tier="agent")

    assert len(adapter.writes) == 1
    sent = adapter.writes[0]
    write = sent["write"]
    assert sent["candidate_uuid"] == CANDIDATE_UUID
    assert sent["namespace"] == NAMESPACE
    assert sent["subject_uuid"] == SUBJECT_UUID
    assert sent["approval_token"] == CLAIMED_TOKEN
    assert sent["read_epoch"] == STORED_EPOCH
    assert write.tier == STORED_TIER
    assert write.rows[0].learned_at == STORED_STARTED_AT
    assert write.rows[0].valid_at == STORED_STARTED_AT
    assert write.rows[0].evidence_tier == STORED_TIER


@pytest.mark.unit
def test_the_evidence_tier_is_passed_to_the_claim() -> None:
    adapter = _claiming_adapter()
    _approve(adapter, namespace=NAMESPACE, evidence_tier="user")

    assert len(adapter.claim_kwargs) == 1
    claim = adapter.claim_kwargs[0]
    assert claim["tier"] == "user"
    assert claim["subject_uuid"] == SUBJECT_UUID
    assert claim["namespace"] == NAMESPACE
    # The claim mints a fresh token; the write uses the one STORED on the node (the fake's claim).
    assert claim["token"] and claim["token"] != CLAIMED_TOKEN
    assert adapter.writes[0]["approval_token"] == CLAIMED_TOKEN
    assert claim["started_at"]


@pytest.mark.unit
def test_a_resumed_binding_candidate_uses_the_stored_tier_not_the_calls() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(
            approval_state="binding",
            approval_token=RESUMED_TOKEN,
            approval_subject_uuid=SUBJECT_UUID,
            approval_tier=STORED_TIER,
            approval_started_at=STORED_STARTED_AT,
            approval_erasure_epoch=STORED_EPOCH,
        ),
        write_result={"status": "written", "assertion_ids": ["a-1"]},
    )
    result = _approve(adapter, namespace=NAMESPACE, evidence_tier="agent")

    assert result["status"] == "approved"
    assert "claim_candidate_approval" not in adapter.calls
    sent = adapter.writes[0]
    assert sent["approval_token"] == RESUMED_TOKEN
    assert sent["read_epoch"] == STORED_EPOCH
    assert sent["write"].tier == STORED_TIER
    assert sent["write"].rows[0].learned_at == STORED_STARTED_AT


# --------------------------------------------------------------------------- done


@pytest.mark.unit
def test_a_done_candidate_is_already_approved_and_projects_pending_rows() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(approval_state="done"),
        pending_ids=["a-1", "a-2"],
    )
    result = _approve(adapter, namespace=NAMESPACE)

    assert result == {"status": "already_approved", "uuid": CANDIDATE_UUID}
    assert "claim_candidate_approval" not in adapter.calls
    assert "write_approved_candidate" not in adapter.calls
    assert adapter.rebuilds == [(SUBJECT_UUID, NAMESPACE)]
    assert adapter.marked == [["a-1", "a-2"]]


@pytest.mark.unit
def test_a_done_candidate_with_no_pending_rows_does_not_rebuild() -> None:
    adapter = _FakeAdapter(candidate=None, approval=_state(approval_state="done"))
    result = _approve(adapter)

    assert result["status"] == "already_approved"
    assert adapter.rebuilds == []
    assert adapter.marked == []


# --------------------------------------------------------------------------- lost claim


@pytest.mark.unit
def test_a_lost_claim_that_rereads_done_is_already_approved() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(),
        claim_result=None,
        rereads=[_state(approval_state="done")],
        pending_ids=["a-1"],
    )
    result = _approve(adapter)

    assert result == {"status": "already_approved", "uuid": CANDIDATE_UUID}
    assert "write_approved_candidate" not in adapter.calls
    assert adapter.marked == [["a-1"]]


@pytest.mark.unit
def test_a_lost_claim_that_rereads_binding_is_approval_in_progress() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(),
        claim_result=None,
        rereads=[_state(approval_state="binding", approval_token="other")],
    )
    result = _approve(adapter)

    assert result == {
        "status": "approval_in_progress", "uuid": CANDIDATE_UUID, "phase": "binding",
    }
    assert "write_approved_candidate" not in adapter.calls
    assert "fail_candidate_approval" not in adapter.calls


@pytest.mark.unit
def test_a_lost_claim_that_rereads_pending_fails_without_changing_state() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(),
        claim_result=None,
        rereads=[_state(approval_state="pending")],
    )
    result = _approve(adapter)

    assert result == {
        "status": "failed",
        "uuid": CANDIDATE_UUID,
        "reason": "subject_unavailable",
    }
    assert "fail_candidate_approval" not in adapter.calls
    assert "write_approved_candidate" not in adapter.calls


@pytest.mark.unit
def test_a_lost_claim_that_rereads_nothing_is_not_found() -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(),
        claim_result=None,
        rereads=[None],
    )
    result = _approve(adapter)

    assert result == {"status": "not_found", "uuid": CANDIDATE_UUID}
    assert "fail_candidate_approval" not in adapter.calls


# --------------------------------------------------------------------------- fenced write


@pytest.mark.unit
def test_a_fenced_write_fails_the_candidate_with_the_fence_reason() -> None:
    adapter = _claiming_adapter(write_result={"status": "fenced", "reason": "epoch_moved"})
    result = _approve(adapter, namespace=NAMESPACE)

    assert result == {
        "status": "failed",
        "uuid": CANDIDATE_UUID,
        "reason": "fenced:epoch_moved",
    }
    assert len(adapter.fail_kwargs) == 1
    assert adapter.fail_kwargs[0]["code"] == "fenced:epoch_moved"
    assert adapter.fail_kwargs[0]["token"] == CLAIMED_TOKEN
    assert adapter.fail_kwargs[0]["namespace"] == NAMESPACE
    assert adapter.rebuilds == []
    assert adapter.marked == []


# --------------------------------------------------------------------------- not_written


@pytest.mark.unit
def test_a_not_written_write_that_rereads_done_is_already_approved() -> None:
    adapter = _claiming_adapter(
        write_result={"status": "not_written"},
        rereads=[_state(approval_state="done")],
        pending_ids=["a-1"],
    )
    result = _approve(adapter)

    assert result == {"status": "already_approved", "uuid": CANDIDATE_UUID}
    assert "fail_candidate_approval" not in adapter.calls
    assert adapter.marked == [["a-1"]]


@pytest.mark.unit
def test_a_not_written_write_still_binding_with_our_token_fails_subject_unavailable() -> None:
    adapter = _claiming_adapter(
        write_result={"status": "not_written"},
        rereads=[_state(approval_state="binding", approval_token=CLAIMED_TOKEN)],
    )
    result = _approve(adapter)

    assert result == {
        "status": "failed",
        "uuid": CANDIDATE_UUID,
        "reason": "subject_unavailable",
    }
    assert [call["code"] for call in adapter.fail_kwargs] == ["subject_unavailable"]
    assert adapter.fail_kwargs[0]["token"] == CLAIMED_TOKEN


@pytest.mark.unit
def test_a_not_written_write_whose_candidate_is_gone_is_not_found() -> None:
    adapter = _claiming_adapter(write_result={"status": "not_written"}, rereads=[None])
    result = _approve(adapter)

    assert result == {"status": "not_found", "uuid": CANDIDATE_UUID}
    assert "fail_candidate_approval" not in adapter.calls


@pytest.mark.unit
def test_a_not_written_write_that_rereads_another_token_is_approval_in_progress() -> None:
    adapter = _claiming_adapter(
        write_result={"status": "not_written"},
        rereads=[_state(approval_state="binding", approval_token="someone-elses")],
    )
    result = _approve(adapter)

    assert result == {
        "status": "approval_in_progress", "uuid": CANDIDATE_UUID, "phase": "binding",
    }
    assert "fail_candidate_approval" not in adapter.calls


# --------------------------------------------------------------------------- subject gone


@pytest.mark.unit
def test_a_missing_subject_profile_fails_subject_unavailable() -> None:
    adapter = _claiming_adapter(profile=None)
    result = _approve(adapter, namespace=NAMESPACE)

    assert result == {
        "status": "failed",
        "uuid": CANDIDATE_UUID,
        "reason": "subject_unavailable",
    }
    assert "write_approved_candidate" not in adapter.calls
    assert [call["code"] for call in adapter.fail_kwargs] == ["subject_unavailable"]


# --------------------------------------------------------------------------- projection is best-effort


@pytest.mark.unit
def test_a_failing_rebuild_does_not_break_the_approved_outcome() -> None:
    adapter = _claiming_adapter(rebuild_raises=True)
    result = _approve(adapter, namespace=NAMESPACE)

    assert result["status"] == "approved"
    assert result["subject_uuid"] == SUBJECT_UUID
    assert result["assertion_ids"] == ["a-1", "a-2"]
    assert adapter.rebuilds == [(SUBJECT_UUID, NAMESPACE)]
    assert adapter.marked == []


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [True, False])
def test_the_rebuild_gets_the_adapters_scalar_history_flag(enabled: bool) -> None:
    adapter = _claiming_adapter(scalar_history_enabled=enabled)
    result = _approve(adapter, namespace=NAMESPACE)

    assert result["status"] == "approved"
    assert adapter.history_flags == [enabled]


@pytest.mark.unit
def test_an_incomplete_rebuild_marks_no_rows_and_the_outcome_is_still_approved() -> None:
    adapter = _claiming_adapter(rebuild_result={"complete": False})
    result = _approve(adapter, namespace=NAMESPACE)

    assert result["status"] == "approved"
    assert adapter.rebuilds == [(SUBJECT_UUID, NAMESPACE)]
    assert adapter.marked == []


@pytest.mark.unit
def test_a_rebuild_without_a_complete_key_marks_no_rows() -> None:
    adapter = _claiming_adapter(rebuild_result={"written": 1})
    result = _approve(adapter, namespace=NAMESPACE)

    assert result["status"] == "approved"
    assert adapter.marked == []


@pytest.mark.unit
def test_a_fenced_rebuild_marks_no_rows() -> None:
    adapter = _claiming_adapter(rebuild_error=CopyFenced("epoch_moved"))
    result = _approve(adapter, namespace=NAMESPACE)

    assert result["status"] == "approved"
    assert adapter.marked == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rebuild_result", "marked"),
    [({"complete": False}, []), ({"complete": True}, [["a-1", "a-2"]])],
)
def test_reapproving_a_done_candidate_checks_the_rebuild_before_marking(
    rebuild_result: dict[str, Any], marked: list[list[str]]
) -> None:
    adapter = _FakeAdapter(
        candidate=None,
        approval=_state(approval_state="done"),
        pending_ids=["a-1", "a-2"],
        rebuild_result=rebuild_result,
    )
    result = _approve(adapter, namespace=NAMESPACE)

    assert result == {"status": "already_approved", "uuid": CANDIDATE_UUID}
    assert adapter.rebuilds == [(SUBJECT_UUID, NAMESPACE)]
    assert adapter.marked == marked


# --------------------------------------------------------------------------- reject


@pytest.mark.unit
@pytest.mark.parametrize(
    ("approval_state", "candidate", "expected"),
    [
        # binding is still a CANDIDATE, so fetch_candidate sees it.
        (
            "binding",
            {"uuid": CANDIDATE_UUID, "structured": _structured(), "approval_state": "binding"},
            "approval_in_progress",
        ),
        # done stays CANDIDATE: fetch_candidate still returns it, the approval read answers
        # already_approved.
    ],
)
def test_reject_of_a_binding_or_done_structured_candidate_is_refused(
    approval_state: str, candidate: dict[str, Any] | None, expected: str
) -> None:
    adapter = _FakeAdapter(candidate=candidate, approval=_state(approval_state=approval_state))
    loop_thread = threading.get_ident()
    result = asyncio.run(_service(adapter).reject(CANDIDATE_UUID, namespace=NAMESPACE))

    phase = {"phase": approval_state} if expected == "approval_in_progress" else {}
    assert result == {"status": expected, "uuid": CANDIDATE_UUID, **phase}
    assert "reject_candidate" not in adapter.calls
    assert [name for name, ident in adapter.threads if ident == loop_thread] == []


@pytest.mark.unit
def test_approve_without_caller_namespace_uses_the_candidates_namespace_everywhere() -> None:
    adapter = _claiming_adapter(approval=_state(namespace="ns-b"))
    result = _approve(adapter, namespace=None)

    assert result["status"] == "approved"
    assert adapter.claim_kwargs[0]["namespace"] == "ns-b"
    assert adapter.writes[0]["namespace"] == "ns-b"
    assert adapter.writes[0]["write"].namespace == "ns-b"
    assert adapter.rebuilds == [(SUBJECT_UUID, "ns-b")]


@pytest.mark.unit
def test_fail_path_uses_the_candidates_namespace() -> None:
    adapter = _claiming_adapter(approval=_state(namespace="ns-b"), profile=None)
    result = _approve(adapter, namespace=None)

    assert result["status"] == "failed"
    assert adapter.fail_kwargs[0]["namespace"] == "ns-b"
