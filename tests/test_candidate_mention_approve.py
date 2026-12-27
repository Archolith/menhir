"""Offline tests for the mention-form candidate APPROVE flow (spec ``spec-e3c2.md``).

``CandidateService.approve`` hands a mention-form structured candidate to
``approve_structured_candidate`` -> ``_approve_mention`` -> ``_advance`` -> ``_write_phase``. The
shared fakes in ``tests/_candidate_mention_fakes.py`` drive the whole state machine: ``MentionAdapter``
is a stateful fake of the graph adapter's candidate-approval surface and ``FakeIngest`` records
``queue_episode_for_enrichment``.

Every graph call of the saga runs through ``asyncio.to_thread`` (the fenced write takes the erasure
fence lock, which must never be taken on the event-loop thread: ``FENCE_LOCK_ON_EVENT_LOOP``), so
``_run`` asserts no adapter call ran on the caller's thread. The ingest call is async and awaited on
the loop, so only the adapter's threads are checked.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from menhir.domain.candidate_write import evidence_text_for
from menhir.domain.ingest import CopySource, episode_ingest_key
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.candidate_approval import episode_enqueue_args
from menhir.services.candidate_service import CandidateService
from tests._candidate_mention_fakes import (
    CANDIDATE,
    EPISODE,
    STARTED_AT,
    SUBJECT,
    TWIN,
    FakeIngest,
    MentionAdapter,
    approval_state,
    entity_row,
    mention_payload,
    processing,
)

pytestmark = pytest.mark.unit

NAMESPACE = "ns-b"
TOKEN = "tok-1"
EVIDENCE_TEXT = evidence_text_for(parse_structured_candidate(mention_payload()))


class _LifecycleStub:
    """The tiny lifecycle stub ``CandidateService`` needs; the structured path never calls it."""

    graphiti_client = None


class _EntityUuidAdapter(MentionAdapter):
    """The entity_uuid form's adapter: it needs ``claim_candidate_approval``, not the ingest claim."""

    def claim_candidate_approval(self, **kwargs: Any) -> dict[str, Any] | None:
        self._rec("claim_candidate_approval", **kwargs)
        current = (self.approval or {}).get("approval_state") or "pending"
        if current not in kwargs.get("allowed_from", ("pending", "failed")):
            return None
        claimed: dict[str, Any] = {
            "approval_state": "binding",
            "approval_token": TOKEN,
            "approval_tier": "user",
            "approval_started_at": STARTED_AT,
            "approval_subject_uuid": SUBJECT,
            "approval_erasure_epoch": 3,
            "namespace": NAMESPACE,
        }
        if self.approval is not None:
            self.approval = {**self.approval, **claimed}
        return claimed


def _run(
    adapter: MentionAdapter, ingest: Any, **approve_kwargs: Any
) -> dict[str, Any]:
    """Approve ``CANDIDATE`` through ``CandidateService`` and assert no adapter call ran on the loop."""
    service = CandidateService(
        graph_adapter=adapter, lifecycle_service=_LifecycleStub(), ingest_service=ingest
    )
    loop_thread = threading.get_ident()
    outcome = asyncio.run(service.approve(CANDIDATE, **approve_kwargs))
    off_loop = [name for name, thread in adapter.threads if thread == loop_thread]
    assert off_loop == [], f"adapter calls ran on the event-loop thread: {off_loop}"
    return outcome


def _ingesting(**overrides: Any) -> dict[str, Any]:
    """An approval read of a mention-form candidate already in the ``ingesting`` phase."""
    state: dict[str, Any] = {
        "approval_state": "ingesting",
        "approval_token": TOKEN,
        "approval_tier": "user",
        "approval_started_at": STARTED_AT,
        "approval_attempts": 1,
        "approval_episode_uuid": EPISODE,
    }
    state.update(overrides)
    return approval_state(**state)


def _binding(**overrides: Any) -> dict[str, Any]:
    """An approval read of a mention-form candidate already in the ``binding`` phase."""
    state: dict[str, Any] = {
        "approval_state": "binding",
        "approval_token": TOKEN,
        "approval_tier": "user",
        "approval_started_at": STARTED_AT,
        "approval_subject_uuid": SUBJECT,
        "approval_episode_uuid": EPISODE,
        "approval_erasure_epoch": 3,
    }
    state.update(overrides)
    return approval_state(**state)


def _write_kwargs(adapter: MentionAdapter) -> dict[str, Any]:
    """The single ``write_approved_candidate`` call's kwargs."""
    writes = adapter.kw.get("write_approved_candidate") or []
    assert len(writes) == 1, f"expected one write, got {len(writes)}"
    return writes[0]


# --------------------------------------------------------------------------- 1. ingest availability
def test_ingest_none_is_unsupported_and_never_claims() -> None:
    adapter = MentionAdapter()
    outcome = _run(adapter, None)
    assert outcome == {"status": "unsupported", "uuid": CANDIDATE, "reason": "ingest_unavailable"}
    assert "claim_candidate_ingest" not in adapter.calls


def test_ingest_disabled_is_unsupported_and_never_claims() -> None:
    adapter = MentionAdapter()
    ingest = FakeIngest(enabled=False)
    outcome = _run(adapter, ingest)
    assert outcome == {"status": "unsupported", "uuid": CANDIDATE, "reason": "ingest_unavailable"}
    assert "claim_candidate_ingest" not in adapter.calls
    assert ingest.calls == []


# --------------------------------------------------------------------------- 2. the happy enqueue step
def test_pending_claim_enqueues_one_evidence_episode() -> None:
    adapter = MentionAdapter(episodes={EPISODE: processing("PENDING")})
    ingest = FakeIngest()
    outcome = _run(adapter, ingest, namespace=None)

    assert len(ingest.calls) == 1
    args, kwargs = ingest.calls[0]
    assert args[0] == EVIDENCE_TEXT
    assert args[1].session_id == f"candidate:{CANDIDATE}"
    assert args[1].user_id == "candidate-approval"
    assert args[2] == "candidate-approval"
    assert kwargs == {
        "namespace": NAMESPACE,
        "idempotency_key": f"candidate-approval:{CANDIDATE}:1",
        # The copy is fenced against the epoch the claim stamped, with the candidate as its source.
        "copy_source": CopySource(erasure_epoch=5, source_uuids=(CANDIDATE,)),
    }

    stored = adapter.kw["set_candidate_episode"]
    assert len(stored) == 1
    assert stored[0]["episode_uuid"] == EPISODE
    assert stored[0]["token"] == TOKEN
    assert adapter.episodes[EPISODE] == processing("PENDING")
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }

    # The claim runs in the candidate's stored namespace, not the caller's None.
    claims = adapter.kw["claim_candidate_ingest"]
    assert len(claims) == 1
    assert claims[0]["namespace"] == NAMESPACE


# --------------------------------------------------------------------------- 3. enqueue args determinism
def test_episode_enqueue_args_are_deterministic() -> None:
    structured = parse_structured_candidate(mention_payload())
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    first = episode_enqueue_args(
        CANDIDATE, structured, namespace=NAMESPACE, attempts=1, started_at=started_at
    )
    second = episode_enqueue_args(
        CANDIDATE, structured, namespace=NAMESPACE, attempts=1, started_at=started_at
    )
    assert first == second

    retry = episode_enqueue_args(
        CANDIDATE, structured, namespace=NAMESPACE, attempts=2, started_at=started_at
    )
    assert retry[1]["idempotency_key"] != first[1]["idempotency_key"]
    assert retry[1]["idempotency_key"] == f"candidate-approval:{CANDIDATE}:2"


# --------------------------------------------------------------------------- 4. enqueue failures
def test_enqueue_raises_fails_the_candidate() -> None:
    adapter = MentionAdapter()
    ingest = FakeIngest(raises=True)
    outcome = _run(adapter, ingest)
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_enqueue_failed"}
    fails = adapter.kw["fail_candidate_approval"]
    assert len(fails) == 1
    assert fails[0]["code"] == "episode_enqueue_failed"


def test_enqueue_failed_status_fails_the_candidate() -> None:
    adapter = MentionAdapter()
    ingest = FakeIngest(status="failed")
    outcome = _run(adapter, ingest)
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_enqueue_failed"}
    assert adapter.kw["fail_candidate_approval"][0]["code"] == "episode_enqueue_failed"


def test_set_candidate_episode_refusal_reports_the_reread_phase() -> None:
    adapter = MentionAdapter(set_episode_ok=False, rereads=[approval_state(approval_state="binding")])
    ingest = FakeIngest()
    outcome = _run(adapter, ingest)
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "binding",
    }
    assert "fail_candidate_approval" not in adapter.calls


# --------------------------------------------------------------------------- 5. resume the episode step
def test_resume_ingesting_without_episode_replays_the_stored_attempt_key() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(approval_episode_uuid=None, approval_attempts=4),
        episodes={EPISODE: processing("PENDING")},
    )
    ingest = FakeIngest()
    outcome = _run(adapter, ingest)

    assert "claim_candidate_ingest" not in adapter.calls
    assert len(ingest.calls) == 1
    assert ingest.calls[0][1]["idempotency_key"] == f"candidate-approval:{CANDIDATE}:4"
    stored = adapter.kw["set_candidate_episode"]
    assert len(stored) == 1
    assert stored[0]["episode_uuid"] == EPISODE
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }


# --------------------------------------------------------------------------- 6. fresh claim keeps a usable episode
def test_fresh_claim_keeps_a_usable_stored_episode() -> None:
    adapter = MentionAdapter(
        approval=approval_state(approval_state="failed", approval_episode_uuid=EPISODE),
        episodes={EPISODE: processing("PENDING")},
    )
    ingest = FakeIngest()
    outcome = _run(adapter, ingest)

    assert "claim_candidate_ingest" in adapter.calls
    assert ingest.calls == []
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }


def test_fresh_claim_replaces_an_erased_stored_episode() -> None:
    adapter = MentionAdapter(
        approval=approval_state(approval_state="failed", approval_episode_uuid=EPISODE),
        claim_result={
            "approval_state": "ingesting", "approval_token": TOKEN, "approval_tier": "user",
            "approval_started_at": STARTED_AT, "approval_attempts": 2,
            "approval_subject_uuid": None, "namespace": NAMESPACE,
        },
        episodes={EPISODE: processing("PENDING", erased_or_marked=True), "ep-new": processing("PENDING")},
    )
    ingest = FakeIngest(episode="ep-new")
    outcome = _run(adapter, ingest)

    assert len(ingest.calls) == 1
    assert ingest.calls[0][1]["idempotency_key"] == f"candidate-approval:{CANDIDATE}:2"
    # Cleared by the claim itself, so a crash right after it cannot resume the erased episode.
    assert adapter.kw["claim_candidate_ingest"][0]["keep_episode_uuid"] is None
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }


def test_fresh_claim_replaces_a_missing_stored_episode() -> None:
    adapter = MentionAdapter(
        approval=approval_state(approval_state="failed", approval_episode_uuid=EPISODE),
        claim_result={
            "approval_state": "ingesting", "approval_token": TOKEN, "approval_tier": "user",
            "approval_started_at": STARTED_AT, "approval_attempts": 2,
            "approval_subject_uuid": None, "namespace": NAMESPACE,
        },
        episodes={EPISODE: None, "ep-new": processing("PENDING")},
    )
    ingest = FakeIngest(episode="ep-new")
    outcome = _run(adapter, ingest)

    assert len(ingest.calls) == 1
    assert ingest.calls[0][1]["idempotency_key"] == f"candidate-approval:{CANDIDATE}:2"
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }


# --------------------------------------------------------------------------- 7. bind then write
def test_ready_episode_binds_and_writes_with_the_episode_sources() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY")},
        mention_rows=[entity_row()],
    )
    outcome = _run(adapter, FakeIngest())

    binds = adapter.kw["bind_candidate_subject"]
    assert len(binds) == 1
    assert binds[0]["subject_uuid"] == SUBJECT
    assert binds[0]["token"] == TOKEN
    assert binds[0]["namespace"] == NAMESPACE

    write = _write_kwargs(adapter)
    assert write["extra_source_uuids"] == [EPISODE, TWIN]
    assert write["namespace"] == NAMESPACE
    assert outcome["status"] == "approved"
    assert outcome["subject_uuid"] == SUBJECT


def test_ready_episode_without_a_twin_writes_only_the_episode_source() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY", resolved_episode_uuid=None)},
        mention_rows=[entity_row()],
    )
    outcome = _run(adapter, FakeIngest())

    assert _write_kwargs(adapter)["extra_source_uuids"] == [EPISODE]
    assert outcome["status"] == "approved"


# --------------------------------------------------------------------------- 8. subject resolution failures
def test_two_matching_rows_fail_subject_ambiguous() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY")},
        mention_rows=[entity_row("e1"), entity_row("e2")],
    )
    outcome = _run(adapter, FakeIngest())

    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "subject_ambiguous"}
    assert "bind_candidate_subject" not in adapter.calls
    assert adapter.kw["fail_candidate_approval"][0]["code"] == "subject_ambiguous"


def test_a_full_mention_page_is_ambiguous() -> None:
    # B9 / F12: the read is capped at 200 rows, so a full page may hide a second match.
    rows = [entity_row("e1")] + [entity_row(f"x{i}", name="other") for i in range(199)]
    adapter = MentionAdapter(
        approval=_ingesting(), episodes={EPISODE: processing("READY")}, mention_rows=rows
    )
    outcome = _run(adapter, FakeIngest())

    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "subject_ambiguous"}
    assert "bind_candidate_subject" not in adapter.calls


def test_ingesting_without_episode_or_ingest_times_out() -> None:
    # B6 / F7: no stored episode and no ingest service in this process must not wait forever.
    started = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    adapter = MentionAdapter(approval=_ingesting(approval_started_at=started, approval_episode_uuid=None))
    outcome = _run(adapter, None)
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_timeout"}


def test_ingesting_without_episode_or_ingest_stays_in_progress_within_the_timeout() -> None:
    adapter = MentionAdapter(approval=_ingesting(approval_episode_uuid=None))
    outcome = _run(adapter, None)
    assert outcome["status"] == "approval_in_progress"


def test_resume_only_never_claims_a_failed_candidate() -> None:
    # B3 / F3: listed as ingesting, failed before the call: skipped, never re-claimed at agent tier.
    adapter = MentionAdapter(approval=approval_state(approval_state="failed"))
    outcome = _run(adapter, FakeIngest(), resume_only=True)
    assert outcome == {"status": "skipped", "uuid": CANDIDATE, "reason": "not_resumable"}
    # The claim statement is asked with an empty allowed-from set, so it matches nothing.
    claims = adapter.kw.get("claim_candidate_ingest", [])
    assert claims and claims[0]["allowed_from"] == ()
    assert adapter.approval is not None and adapter.approval["approval_state"] == "failed"


def test_no_matching_row_fails_subject_not_found() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY")},
        mention_rows=[],
    )
    outcome = _run(adapter, FakeIngest())

    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "subject_not_found"}
    assert "bind_candidate_subject" not in adapter.calls


def test_lost_bind_with_the_same_token_fails_subject_unavailable() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY")},
        mention_rows=[entity_row()],
        bind_result=None,
        rereads=[_ingesting()],
    )
    outcome = _run(adapter, FakeIngest())

    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "subject_unavailable"}
    assert adapter.kw["fail_candidate_approval"][0]["code"] == "subject_unavailable"


# --------------------------------------------------------------------------- 9. unusable episodes
def test_missing_episode_fails_episode_failed() -> None:
    adapter = MentionAdapter(approval=_ingesting(), episodes={})
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_failed"}
    assert adapter.kw["fail_candidate_approval"][0]["code"] == "episode_failed"


def test_erased_episode_fails_episode_failed() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={EPISODE: processing("READY", erased_or_marked=True)},
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_failed"}


def test_terminally_parked_episode_fails_episode_failed() -> None:
    failed_at = "2026-01-01T00:00:05+00:00"
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={
            EPISODE: processing(
                "FAILED", retry_parked_reason="terminal", retry_parked_for=failed_at,
                failed_at=failed_at,
            )
        },
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_failed"}


def test_exhausted_parked_episode_fails_episode_failed() -> None:
    failed_at = "2026-01-01T00:00:05+00:00"
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={
            EPISODE: processing(
                "FAILED", retry_parked_reason="exhausted", retry_parked_for=failed_at,
                failed_at=failed_at,
            )
        },
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_failed"}


def test_terminal_park_of_an_earlier_failure_stays_retryable() -> None:
    adapter = MentionAdapter(
        approval=_ingesting(),
        episodes={
            EPISODE: processing(
                "FAILED", retry_parked_reason="terminal",
                retry_parked_for="2026-01-01T00:00:01+00:00",
                failed_at="2026-01-01T00:00:05+00:00",
            )
        },
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }
    assert "fail_candidate_approval" not in adapter.calls


# --------------------------------------------------------------------------- 10. the episode timeout
def test_pending_episode_past_the_timeout_fails_episode_timeout() -> None:
    started = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    adapter = MentionAdapter(
        approval=_ingesting(approval_started_at=started),
        episodes={EPISODE: processing("PENDING")},
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_timeout"}
    assert adapter.kw["fail_candidate_approval"][0]["code"] == "episode_timeout"


def test_pending_episode_within_the_timeout_stays_in_progress() -> None:
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    adapter = MentionAdapter(
        approval=_ingesting(approval_started_at=started),
        episodes={EPISODE: processing("PENDING")},
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting",
    }


def test_ready_episode_past_the_timeout_still_binds() -> None:
    started = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    adapter = MentionAdapter(
        approval=_ingesting(approval_started_at=started),
        episodes={EPISODE: processing("READY")},
        mention_rows=[entity_row()],
    )
    outcome = _run(adapter, FakeIngest())
    assert outcome["status"] == "approved"
    assert outcome["subject_uuid"] == SUBJECT


# --------------------------------------------------------------------------- 11. resume the binding phase
def test_resume_binding_writes_with_the_episode_sources() -> None:
    adapter = MentionAdapter(
        approval=_binding(), episodes={EPISODE: processing()},
    )
    ingest = FakeIngest()
    outcome = _run(adapter, ingest)

    assert "claim_candidate_ingest" not in adapter.calls
    assert ingest.calls == []
    assert _write_kwargs(adapter)["extra_source_uuids"] == [EPISODE, TWIN]
    assert outcome["status"] == "approved"


def test_resume_binding_without_an_episode_writes_no_extra_sources() -> None:
    adapter = MentionAdapter(approval=_binding(approval_episode_uuid=None))
    ingest = FakeIngest()
    outcome = _run(adapter, ingest)

    assert "claim_candidate_ingest" not in adapter.calls
    assert ingest.calls == []
    assert "extra_source_uuids" not in _write_kwargs(adapter)
    assert outcome["status"] == "approved"


# --------------------------------------------------------------------------- 12. rejecting and done
def test_rejecting_candidate_reports_the_rejecting_phase() -> None:
    adapter = MentionAdapter(approval=approval_state(approval_state="rejecting"))
    outcome = _run(adapter, FakeIngest())
    assert outcome == {
        "status": "approval_in_progress", "uuid": CANDIDATE, "phase": "rejecting",
    }
    assert "claim_candidate_ingest" not in adapter.calls


def test_done_candidate_is_already_approved() -> None:
    adapter = MentionAdapter(approval=approval_state(approval_state="done"))
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "already_approved", "uuid": CANDIDATE}
    assert "claim_candidate_ingest" not in adapter.calls


# --------------------------------------------------------------------------- 13. the entity_uuid form
def test_entity_uuid_form_writes_without_extra_sources() -> None:
    structured = {"entity_uuid": "ent-x", "rows": mention_payload()["rows"]}
    adapter = _EntityUuidAdapter(approval=approval_state(structured=structured))
    outcome = _run(adapter, FakeIngest())

    assert "claim_candidate_approval" in adapter.calls
    assert "claim_candidate_ingest" not in adapter.calls
    assert "extra_source_uuids" not in _write_kwargs(adapter)
    assert outcome["status"] == "approved"
    assert outcome["subject_uuid"] == SUBJECT


# --------------------------------------------------------------------------- 14. fenced evidence copy
@pytest.mark.parametrize("reason", ["epoch_moved", "erasing_ops", "source_marked"])
def test_a_fenced_evidence_copy_fails_the_candidate_and_stores_no_episode(reason: str) -> None:
    adapter = MentionAdapter()
    outcome = _run(adapter, FakeIngest(raises=CopyFenced(reason)))
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": f"fenced:{reason}"}
    assert adapter.kw["fail_candidate_approval"][0]["code"] == f"fenced:{reason}"
    assert "set_candidate_episode" not in adapter.calls


@pytest.mark.parametrize("ingest_kwargs", [{"raises": True}, {"status": "failed"}])
def test_a_failed_enqueue_that_committed_its_episode_continues_with_it(
    ingest_kwargs: dict[str, Any],
) -> None:
    # The episode holds the quotes: failing without recording it would hide it from a reject.
    adapter = MentionAdapter(committed_episode=EPISODE, episodes={EPISODE: processing("PENDING")})
    outcome = _run(adapter, FakeIngest(**ingest_kwargs))
    assert outcome == {"status": "approval_in_progress", "uuid": CANDIDATE, "phase": "ingesting"}
    assert adapter.kw["find_episode_by_ingest_key"][0]["ingest_key"] == episode_ingest_key(
        f"candidate-approval:{CANDIDATE}:1", NAMESPACE
    )
    assert adapter.kw["set_candidate_episode"][0]["episode_uuid"] == EPISODE
    assert "fail_candidate_approval" not in adapter.calls


def test_a_timeout_records_the_attempts_committed_episode_before_failing() -> None:
    started = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    adapter = MentionAdapter(
        approval=_ingesting(approval_started_at=started, approval_episode_uuid=None),
        committed_episode=EPISODE,
    )
    outcome = _run(adapter, None)
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "episode_timeout"}
    assert adapter.kw["set_candidate_episode"][0]["episode_uuid"] == EPISODE
    assert adapter.calls.index("set_candidate_episode") < adapter.calls.index(
        "fail_candidate_approval"
    )


# --------------------------------------------------------------------------- 15. write errors
def test_a_permanent_write_error_fails_the_claim() -> None:
    adapter = MentionAdapter(approval=_binding(), write_raises=ValueError("bad row"))
    outcome = _run(adapter, FakeIngest())
    assert outcome == {"status": "failed", "uuid": CANDIDATE, "reason": "write_failed"}


def test_a_transient_write_error_propagates_and_keeps_the_claim() -> None:
    from neo4j.exceptions import SessionExpired

    adapter = MentionAdapter(approval=_binding(), write_raises=SessionExpired("gone"))
    with pytest.raises(SessionExpired):
        _run(adapter, FakeIngest())
    assert "fail_candidate_approval" not in adapter.calls
    assert adapter.approval is not None and adapter.approval["approval_state"] == "binding"
