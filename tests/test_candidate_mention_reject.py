"""Offline tests for the mention-form candidate REJECT flow (spec ``spec-e3c2.md`` R4.4).

``CandidateService.reject`` hands a mention-form structured candidate to
``reject_mention_candidate``: a candidate that owns an evidence episode is moved to ``rejecting``
(``begin_candidate_reject``), the episode is erased through the erasure coordinator, and only then
is the candidate deleted (``reject_candidate``). A candidate with no stored episode, or the
``entity_uuid`` form, keeps the plain reject path.

The shared fakes in ``tests/_candidate_mention_fakes.py`` drive the flow: ``MentionAdapter`` is a
stateful fake of the graph adapter's candidate-approval surface and ``FakeErasure`` records
``erase_memory``. Every graph call and the erase run through ``asyncio.to_thread`` (the erasure
fence lock must never be taken on the event-loop thread: ``FENCE_LOCK_ON_EVENT_LOOP``), so ``_run``
asserts no adapter call and no erase ran on the caller's thread.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from menhir.services.candidate_service import CandidateService
from tests._candidate_mention_fakes import (
    CANDIDATE,
    EPISODE,
    FakeErasure,
    MentionAdapter,
    approval_state,
)

pytestmark = pytest.mark.unit

NAMESPACE = "ns-b"
BEGIN_RESULT = {
    "approval_episode_uuid": EPISODE,
    "approval_state": "rejecting",
    "approval_reject_token": "tok-reject-1",
}


class _LifecycleStub:
    """The tiny lifecycle stub ``CandidateService`` needs; the structured path never calls it."""

    graphiti_client = None


def _service(adapter: MentionAdapter, erasure: FakeErasure) -> CandidateService:
    return CandidateService(
        graph_adapter=adapter,  # type: ignore[arg-type]
        lifecycle_service=_LifecycleStub(),  # type: ignore[arg-type]
        erasure_coordinator=erasure,
    )


def _run(
    adapter: MentionAdapter, erasure: FakeErasure, **reject_kwargs: Any
) -> dict[str, Any]:
    """Reject ``CANDIDATE`` and assert no adapter call or erase ran on the caller's thread."""
    loop_thread = threading.get_ident()
    outcome = asyncio.run(_service(adapter, erasure).reject(CANDIDATE, **reject_kwargs))
    on_loop = [name for name, ident in adapter.threads if ident == loop_thread]
    assert on_loop == [], f"adapter calls ran on the event-loop thread: {on_loop}"
    assert [ident for ident in erasure.threads if ident == loop_thread] == [], (
        "the erase ran on the event-loop thread"
    )
    return outcome


def _failed(**overrides: Any) -> dict[str, Any]:
    """An approval read of a mention-form candidate that failed an approval attempt."""
    state: dict[str, Any] = {"approval_state": "failed", "approval_episode_uuid": EPISODE}
    state.update(overrides)
    return approval_state(**state)


def _rejecting(**overrides: Any) -> dict[str, Any]:
    """An approval read of a mention-form candidate already in the ``rejecting`` phase."""
    state: dict[str, Any] = {"approval_state": "rejecting", "approval_episode_uuid": EPISODE}
    state.update(overrides)
    return approval_state(**state)


# --------------------------------------------------------------------------- failed -> rejected


def test_a_failed_mention_candidate_begins_erases_and_rejects() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert outcome["uuid"] == CANDIDATE
    assert outcome["cluster_id"] == "P1"
    assert adapter.calls == [
        "fetch_candidate",
        "read_candidate_approval",
        "begin_candidate_reject",
        "reject_candidate",
    ]
    assert erasure.calls == [(EPISODE, NAMESPACE)]


def test_the_erase_uses_the_candidates_own_namespace_when_the_caller_passes_none() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=None)

    assert outcome["status"] == "rejected"
    assert erasure.calls == [(EPISODE, NAMESPACE)]
    assert adapter.kw["begin_candidate_reject"][0]["namespace"] == NAMESPACE
    assert adapter.kw["reject_candidate"][0]["namespace"] == NAMESPACE


def test_a_graph_already_absent_erase_still_rejects() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("graph_already_absent")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert outcome["cluster_id"] == "P1"
    assert "abort_candidate_reject" not in adapter.calls
    assert "reject_candidate" in adapter.calls


def test_an_episode_already_erased_by_an_interrupted_reject_still_rejects() -> None:
    from menhir.services.erasure_coordinator import NOTHING_TO_ERASE

    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    outcome = _run(adapter, FakeErasure(NOTHING_TO_ERASE), namespace=NAMESPACE)
    assert outcome["status"] == "rejected"


def test_an_incomplete_erase_keeps_the_candidate() -> None:
    from menhir.services.erasure_coordinator import ERASED_INCOMPLETE

    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    outcome = _run(adapter, FakeErasure(ERASED_INCOMPLETE), namespace=NAMESPACE)
    assert outcome["reason"] == f"reject_erase_failed:{ERASED_INCOMPLETE}"
    assert "reject_candidate" not in adapter.calls


# --------------------------------------------------------------------------- erase failure


def test_a_failed_erase_aborts_the_reject_and_never_deletes_the_candidate() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("not_found")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome == {
        "status": "failed",
        "uuid": CANDIDATE,
        "reason": "reject_erase_failed:not_found",
    }
    assert adapter.kw["abort_candidate_reject"][0]["code"] == "reject_erase_failed:not_found"
    assert "reject_candidate" not in adapter.calls


def test_a_resume_after_an_aborted_reject_begins_again() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("not_found")
    first = _run(adapter, erasure, namespace=NAMESPACE)
    assert first["status"] == "failed"
    assert adapter.approval is not None
    assert adapter.approval["approval_state"] == "failed"

    erasure.reason = "erased"
    second = _run(adapter, erasure, namespace=NAMESPACE)

    assert second["status"] == "rejected"
    assert adapter.calls.count("begin_candidate_reject") == 2
    assert adapter.calls.count("reject_candidate") == 1
    assert erasure.calls == [(EPISODE, NAMESPACE), (EPISODE, NAMESPACE)]


# --------------------------------------------------------------------------- rejecting resume


def test_a_stale_rejecting_candidate_is_reclaimed_with_a_new_token() -> None:
    adapter = MentionAdapter(approval=_rejecting(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert outcome["cluster_id"] == "P1"
    assert "begin_candidate_reject" in adapter.calls
    assert erasure.calls == [(EPISODE, NAMESPACE)]
    assert "reject_candidate" in adapter.calls


# --------------------------------------------------------------------------- lost begin


def test_a_lost_begin_that_rereads_ingesting_is_approval_in_progress_and_erases_nothing() -> None:
    adapter = MentionAdapter(
        approval=_failed(),
        begin_result=None,
        rereads=[approval_state(approval_state="ingesting", approval_episode_uuid=EPISODE)],
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "approval_in_progress"
    assert outcome["uuid"] == CANDIDATE
    assert erasure.calls == []
    assert "reject_candidate" not in adapter.calls


# --------------------------------------------------------------------------- refused up front


@pytest.mark.parametrize("approval_state_name", ["ingesting", "binding"])
def test_an_ingesting_or_binding_candidate_is_refused_before_any_erase(
    approval_state_name: str,
) -> None:
    adapter = MentionAdapter(
        approval=approval_state(
            approval_state=approval_state_name, approval_episode_uuid=EPISODE
        )
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": approval_state_name,
    }
    assert erasure.calls == []
    assert "begin_candidate_reject" not in adapter.calls
    assert "reject_candidate" not in adapter.calls


def test_a_done_mention_candidate_is_already_approved_and_erases_nothing() -> None:
    adapter = MentionAdapter(
        approval=approval_state(approval_state="done", approval_episode_uuid=EPISODE)
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome == {"status": "already_approved", "uuid": CANDIDATE}
    assert erasure.calls == []
    assert "begin_candidate_reject" not in adapter.calls
    assert "reject_candidate" not in adapter.calls


# --------------------------------------------------------------------------- plain reject paths


def test_a_mention_candidate_with_no_stored_episode_takes_the_plain_reject() -> None:
    adapter = MentionAdapter(
        approval=approval_state(approval_state="pending", approval_episode_uuid=None)
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert outcome["cluster_id"] == "P1"
    assert "reject_candidate" in adapter.calls
    assert "begin_candidate_reject" not in adapter.calls
    assert erasure.calls == []


def test_an_entity_uuid_candidate_with_an_episode_erases_it_and_rejects() -> None:
    adapter = MentionAdapter(
        approval=approval_state(
            approval_state="pending",
            approval_episode_uuid=EPISODE,
            structured={"entity_uuid": "ent-m1", "rows": []},
        ),
        begin_result=dict(BEGIN_RESULT),
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert "begin_candidate_reject" in adapter.calls
    assert erasure.calls == [(EPISODE, NAMESPACE)]
    assert adapter.kw["reject_candidate"][0]["reject_token"] == "tok-reject-1"


# --------------------------------------------------------------------------- S5: the reject claim


def test_the_delete_presents_the_reject_claim_token() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert adapter.kw["reject_candidate"][0]["reject_token"] == "tok-reject-1"
    assert adapter.approval is None


def test_a_fresh_rejecting_claim_of_another_caller_is_approval_in_progress() -> None:
    adapter = MentionAdapter(
        approval=_rejecting(approval_reject_token="tok-A"),
        begin_result=None,
        rereads=[_rejecting(approval_reject_token="tok-A")],
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "approval_in_progress"
    assert outcome["uuid"] == CANDIDATE
    assert erasure.calls == []
    assert "reject_candidate" not in adapter.calls
    assert adapter.approval is not None


def test_a_stale_rejecting_claim_is_reclaimed_under_a_new_token() -> None:
    adapter = MentionAdapter(
        approval=_rejecting(approval_reject_token="tok-A"),
        begin_result=dict(BEGIN_RESULT),
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert adapter.kw["begin_candidate_reject"][0]["namespace"] == NAMESPACE
    assert erasure.calls == [(EPISODE, NAMESPACE)]
    assert adapter.kw["reject_candidate"][0]["reject_token"] == "tok-reject-1"
    # The stale claim's token deletes nothing: the node is gone, and it never held the claim.
    assert adapter.reject_candidate(CANDIDATE, namespace=NAMESPACE, reject_token="tok-A") is False


def test_every_evidence_episode_is_erased_once_in_order() -> None:
    adapter = MentionAdapter(
        approval=_failed(
            approval_episode_uuid="ep-2", approval_episode_uuids=["ep-1", "ep-2"]
        ),
        begin_result={
            **BEGIN_RESULT,
            "approval_episode_uuid": "ep-2",
            "approval_episode_uuids": ["ep-1", "ep-2"],
        },
    )
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert erasure.calls == [("ep-1", NAMESPACE), ("ep-2", NAMESPACE)]


def test_a_failed_erase_whose_abort_loses_the_claim_is_never_failed() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("not_found")
    erasure.on_erase = lambda: setattr(adapter, "approval", None)  # deleted by another caller
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome == {"status": "not_found", "uuid": CANDIDATE}
    assert "abort_candidate_reject" in adapter.calls
    assert "reject_candidate" not in adapter.calls


def test_a_failed_erase_whose_abort_loses_the_claim_to_a_new_claim_is_in_progress() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("not_found")
    erasure.on_erase = lambda: setattr(
        adapter, "approval", _rejecting(approval_reject_token="tok-B")
    )
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "approval_in_progress"
    assert "reject_candidate" not in adapter.calls

# --------------------------------------------------------------------------- coordinator seam


def test_the_preset_erasure_coordinator_is_returned() -> None:
    erasure = FakeErasure("erased")
    service = _service(MentionAdapter(), erasure)

    assert service._coordinator() is erasure


def test_the_erasure_coordinator_is_built_lazily_and_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[Any] = []

    class _StubCoordinator:
        def __init__(self, *, graph_adapter: Any) -> None:
            self.graph_adapter = graph_adapter
            built.append(self)

    monkeypatch.setattr(
        "menhir.services.erasure_coordinator.ErasureCoordinator", _StubCoordinator
    )
    adapter = MentionAdapter()
    service = CandidateService(
        graph_adapter=adapter,  # type: ignore[arg-type]
        lifecycle_service=_LifecycleStub(),  # type: ignore[arg-type]
    )

    first = service._coordinator()
    second = service._coordinator()

    assert first is second
    assert len(built) == 1
    assert first.graph_adapter is adapter


# --------------------------------------------------------------------------- owner opt-out


def test_a_reject_erases_its_episode_without_expanding_to_the_owner() -> None:
    adapter = MentionAdapter(approval=_failed(), begin_result=dict(BEGIN_RESULT))
    erasure = FakeErasure("erased")
    outcome = _run(adapter, erasure, namespace=NAMESPACE)

    assert outcome["status"] == "rejected"
    assert erasure.include_owner == [False]
