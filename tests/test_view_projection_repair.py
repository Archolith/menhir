from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.view_projection_repair import (
    ViewProjectionRepairClaim,
    ViewProjectionRepairRepository,
)
from menhir.services.view_projection_repair import ViewProjectionRepairService


def _claim(**changes: Any) -> ViewProjectionRepairClaim:
    base = ViewProjectionRepairClaim(
        repair_key="op-1\x1fview-1",
        owner_id="worker-f",
        claim_token="token-1",
        view_uuid="view-1",
        view_key="ns\x1fsubject\x1fscalar_state\x1fslot",
        view_kind="scalar_state",
        view_subtype="scalar_state",
        source_family="typed_scalar_assertions",
        namespace="ns",
        namespace_key="ns",
        fence_generation=4,
        subject_uuid="subject-1",
        predicate="",
        domain="",
        attempt_count=2,
    )
    return replace(base, **changes)


class _Neo4j:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}, kwargs))
        return self.responses.pop(0)


@pytest.mark.unit
def test_claim_is_locked_then_rechecks_eligibility_and_captures_fences() -> None:
    neo4j = _Neo4j([[
        {
            "repair_key": "r1",
            "owner_id": "worker-f",
            "claim_token": "opaque",
            "view_uuid": "v1",
            "view_key": "vk",
            "view_kind": "timeline",
            "view_subtype": "event_timeline",
            "source_family": "typed_event_assertions",
            "namespace": "ns",
            "namespace_key": "ns",
            "fence_generation": 7,
            "subject_uuid": "subject-1",
            "predicate": "purchased",
            "domain": "collecting",
            "attempt_count": 3,
        }
    ]])
    repo = ViewProjectionRepairRepository(neo4j)  # type: ignore[arg-type]

    claims = repo.claim_pending(owner_id="worker-f", limit=3, lease_seconds=90)

    query, params, kwargs = neo4j.calls[0]
    lock_at = query.index("SET r.claim_lock_version")
    assert query.index("WHERE r.status IN ['pending', 'failed', 'blocked']", lock_at) > lock_at
    assert "r.claim_token = randomUUID()" in query
    assert "duration({seconds: $lease_seconds})" in query
    assert "r.attempt_count = coalesce(r.attempt_count, 0) + 1" in query
    assert "r.claimed_fence_generation = coalesce(f.generation, 0)" in query
    assert params == {
        "owner_id": "worker-f", "limit": 3, "lease_seconds": 90,
        "operation_scoped_kinds": ["INGEST_APPLY_SCALAR_REBUILD"],
    }
    assert kwargs.get("safe_to_reexecute", False) is False
    assert claims[0].predicate == "purchased"
    assert claims[0].fence_generation == 7


@pytest.mark.unit
def test_completion_is_conditional_on_token_lease_fence_and_projection_identity() -> None:
    neo4j = _Neo4j([[{"completed": 1}]])
    repo = ViewProjectionRepairRepository(neo4j)  # type: ignore[arg-type]

    assert repo.complete(_claim()) is True

    query, params, _ = neo4j.calls[0]
    assert "r.claim_owner = $owner_id" in query
    assert "r.claim_token = $claim_token" in query
    assert "r.lease_expires_at > datetime()" in query
    assert "coalesce(f.generation, 0) = r.claimed_fence_generation" in query
    assert "all(v IN current_versions WHERE" in query
    assert "v.view_subject_uuid" in query
    assert "v.view_predicate" in query
    assert params == {
        "repair_key": "op-1\x1fview-1",
        "owner_id": "worker-f",
        "claim_token": "token-1",
    }


@pytest.mark.unit
def test_stale_or_superseded_claim_cannot_complete() -> None:
    neo4j = _Neo4j([[]])
    repo = ViewProjectionRepairRepository(neo4j)  # type: ignore[arg-type]

    assert repo.complete(_claim(claim_token="stale-token")) is False


@pytest.mark.unit
def test_retryable_failure_records_error_and_increments_failure_count() -> None:
    neo4j = _Neo4j([[{"updated": 1}]])
    repo = ViewProjectionRepairRepository(neo4j)  # type: ignore[arg-type]

    assert repo.fail(_claim(), "fold failed") is True

    query, params, _ = neo4j.calls[0]
    assert "r.failure_count = coalesce(r.failure_count, 0) + 1" in query
    assert params["status"] == "failed"
    assert params["error"] == "fold failed"
    assert params["terminal"] is False


class _Store:
    def __init__(self, claims: list[ViewProjectionRepairClaim]) -> None:
        self.claims = claims
        self.completed: list[str] = []
        self.failed: list[tuple[str, str]] = []
        self.terminal: list[tuple[str, str]] = []
        self.claim_args: dict[str, Any] = {}

    def claim_pending(self, **kwargs: Any) -> list[ViewProjectionRepairClaim]:
        self.claim_args = kwargs
        return list(self.claims)

    def complete(self, claim: ViewProjectionRepairClaim) -> bool:
        self.completed.append(claim.repair_key)
        return True

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool:
        self.failed.append((claim.repair_key, error))
        return True

    def terminal_not_rebuildable(self, claim: ViewProjectionRepairClaim, reason: str) -> bool:
        self.terminal.append((claim.repair_key, reason))
        return True


class _Scalar:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("state", subject_uuid, kwargs))
        return {"complete": True}

    def rebuild_scalar_history(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("history", subject_uuid, kwargs))
        return {"complete": True}


@pytest.mark.unit
def test_dispatches_scalar_kinds_to_existing_deterministic_apis() -> None:
    store = _Store([
        _claim(repair_key="state", view_kind="scalar_state"),
        _claim(repair_key="history", view_kind="scalar_history", view_subtype="scalar_history"),
    ])
    scalar = _Scalar()
    service = ViewProjectionRepairService(store, scalar_rebuilder=scalar)

    result = service.run_pending(owner_id="worker-f", limit=5, lease_seconds=60)

    assert [call[:2] for call in scalar.calls] == [
        ("state", "subject-1"),
        ("history", "subject-1"),
    ]
    assert all(call[2] == {"namespace": "ns", "source": "view-projection-repair"}
               for call in scalar.calls)
    assert store.completed == ["state", "history"]
    assert result["complete"] == 2


@pytest.mark.unit
def test_archived_event_timeline_receipts_are_terminal_not_rebuildable() -> None:
    # The event-history rebuild was archived: a receipt for an event timeline (by subtype or by
    # source family, with or without lane fields) is terminal, not a failure and not a rebuild.
    store = _Store([
        _claim(repair_key="by-subtype", view_kind="timeline", view_subtype="event_timeline",
               predicate="purchased", domain="collecting"),
        _claim(repair_key="by-family", view_kind="timeline", view_subtype="",
               source_family="typed_event_assertions", predicate=""),
    ])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_Scalar())

    result = service.run_pending(owner_id="worker-f")

    assert [key for key, _ in store.terminal] == ["by-subtype", "by-family"]
    assert result["terminal_not_rebuildable"] == 2
    assert result["failed"] == 0


@pytest.mark.unit
def test_legacy_timeline_and_admission_audit_are_terminal() -> None:
    store = _Store([
        _claim(repair_key="timeline", view_kind="timeline", view_subtype="legacy_timeline"),
        _claim(repair_key="audit", view_kind="admission_audit", view_subtype="admission_audit"),
    ])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_Scalar())

    result = service.run_pending(owner_id="worker-f")

    assert [key for key, _ in store.terminal] == ["timeline", "audit"]
    assert result["terminal_not_rebuildable"] == 2


@pytest.mark.unit
def test_counter_is_retryable_failure_without_fake_deterministic_rebuild() -> None:
    scalar = _Scalar()
    store = _Store([_claim(view_kind="counter", view_subtype="counter")])
    service = ViewProjectionRepairService(store, scalar_rebuilder=scalar)

    result = service.run_pending(owner_id="worker-f")

    assert scalar.calls == []
    assert "namespace-wide reperception" in store.failed[0][1]
    assert result["failed"] == 1


@pytest.mark.unit
def test_incomplete_rebuild_records_actionable_failure_details() -> None:
    class _IncompleteScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            return {"complete": False, "stale_skipped": [{"view_key": "slot-1"}]}

    store = _Store([_claim()])
    service = ViewProjectionRepairService(
        store, scalar_rebuilder=_IncompleteScalar())

    service.run_pending(owner_id="worker-f")

    assert "stale_skipped" in store.failed[0][1]


@pytest.mark.unit
def test_completion_rejected_after_dispatch_is_reported_as_lost_claim() -> None:
    class _LostStore(_Store):
        def complete(self, claim: ViewProjectionRepairClaim) -> bool:
            return False

    store = _LostStore([_claim()])
    service = ViewProjectionRepairService(
        store, scalar_rebuilder=_Scalar())

    result = service.run_pending(owner_id="worker-f")

    assert result["complete"] == 0
    assert result["lost_claim"] == 1


@pytest.mark.unit
def test_missing_graph_operation_surfaces_without_burning_retry_budget() -> None:
    # #1254: a permanent capability gap must propagate out of run_pending instead of
    # being recorded as a dispatch failure against the claim.
    class _MissingOpScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            raise GraphOperationNotImplemented("falkor", "rebuild_scalar_state")

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_MissingOpScalar())

    with pytest.raises(GraphOperationNotImplemented):
        service.run_pending(owner_id="worker-f")

    assert store.failed == []
    assert store.completed == []
    assert store.terminal == []


@pytest.mark.unit
def test_transient_dispatch_error_still_records_failure() -> None:
    class _TransientScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("connection reset")

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_TransientScalar())

    result = service.run_pending(owner_id="worker-f")

    assert result["failed"] == 1
    assert len(store.failed) == 1
    assert "RuntimeError" in store.failed[0][1]


@pytest.mark.unit
def test_missing_operation_mid_batch_releases_current_and_remaining_claims() -> None:
    # #1254 follow-up: the aborted pass must not leave undispatched claims leased
    # until expiry, nor burn attempt/failure budget on any of them.
    class _ReleasingStore(_Store):
        def __init__(self, claims: list[ViewProjectionRepairClaim]) -> None:
            super().__init__(claims)
            self.released: list[str] = []

        def release(self, claim: ViewProjectionRepairClaim) -> bool:
            self.released.append(claim.repair_key)
            return True

    class _FailSecondScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            if subject_uuid == "subject-2":
                raise GraphOperationNotImplemented("falkor", "rebuild_scalar_state")
            return {"complete": True}

    store = _ReleasingStore([
        _claim(repair_key="k1", subject_uuid="subject-1"),
        _claim(repair_key="k2", subject_uuid="subject-2"),
        _claim(repair_key="k3", subject_uuid="subject-3"),
    ])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_FailSecondScalar())

    with pytest.raises(GraphOperationNotImplemented):
        service.run_pending(owner_id="worker-f")

    assert store.completed == ["k1"]
    assert store.released == ["k2", "k3"]
    assert store.failed == []
    assert store.terminal == []


@pytest.mark.unit
def test_missing_erasure_receipt_identity_fails_closed_and_pass_is_empty_idempotent() -> None:
    store = _Store([_claim(subject_uuid="")])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_Scalar())

    result = service.run_pending(owner_id="worker-f")

    assert "subject_uuid" in store.failed[0][1]
    assert result["failed"] == 1

    empty = _Store([])
    second = ViewProjectionRepairService(
        empty, scalar_rebuilder=_Scalar()).run_pending(owner_id="worker-f")
    assert second == {
        "claimed": 0,
        "complete": 0,
        "failed": 0,
        "terminal_not_rebuildable": 0,
        "lost_claim": 0,
        "results": [],
    }


@pytest.mark.unit
def test_missing_receipt_identity_message_lists_only_field_names() -> None:
    store = _Store([_claim(view_key="", subject_uuid="")])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_Scalar())

    result = service.run_pending(owner_id="worker-f")

    expected = "repair receipt missing required projection identity fields: view_key, subject_uuid"
    assert store.failed[0][1] == expected
    assert result["results"][0]["detail"] == expected


@pytest.mark.unit
def test_raising_rebuilder_stores_only_the_exception_type_name() -> None:
    sentinel = "view-secret-sentinel"

    class _RaisingScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            raise ValueError(f"cannot fold View text {sentinel}")

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_RaisingScalar())

    result = service.run_pending(owner_id="worker-f")

    assert store.failed == [("op-1\x1fview-1", "ValueError")]
    assert result["results"][0]["detail"] == "ValueError"
    assert sentinel not in str(store.failed)
    assert sentinel not in repr(result)


@pytest.mark.unit
def test_rebuild_reason_keeps_only_a_leading_identifier() -> None:
    class _ReasonScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            return {"complete": False, "reason": "ValueError: sentinel view text"}

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_ReasonScalar())

    result = service.run_pending(owner_id="worker-f")

    assert store.failed[0][1] == "ValueError"
    assert result["results"][0]["detail"] == "ValueError"
    assert "sentinel" not in str(store.failed)


@pytest.mark.unit
def test_free_text_rebuild_reason_and_error_become_fixed_text() -> None:
    class _FreeTextScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            if subject_uuid == "subject-2":
                return {"complete": False, "error": "View row ns/slot holds sentinel text"}
            return {"complete": False, "reason": "slot busy now"}

    store = _Store([
        _claim(repair_key="reason", subject_uuid="subject-1"),
        _claim(repair_key="error", subject_uuid="subject-2"),
    ])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_FreeTextScalar())

    result = service.run_pending(owner_id="worker-f")

    assert store.failed == [("reason", "rebuild failed"), ("error", "rebuild failed")]
    assert [entry["detail"] for entry in result["results"]] == ["rebuild failed", "rebuild failed"]
    assert "sentinel" not in str(store.failed)


@pytest.mark.unit
def test_rebuild_error_exception_instance_stores_only_its_type_name() -> None:
    sentinel = "view-secret-sentinel"

    class _ErrorScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            return {"complete": False, "error": ValueError(f"View text {sentinel}")}

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_ErrorScalar())

    result = service.run_pending(owner_id="worker-f")

    assert store.failed[0][1] == "ValueError"
    assert sentinel not in str(store.failed)
    assert sentinel not in repr(result)


@pytest.mark.unit
def test_incomplete_rebuild_detail_keeps_only_the_stale_skipped_field_name() -> None:
    class _StaleScalar(_Scalar):
        def rebuild_scalar_state(self, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
            return {"complete": False, "stale_skipped": [{"view_key": "sentinel-slot"}]}

    store = _Store([_claim()])
    service = ViewProjectionRepairService(store, scalar_rebuilder=_StaleScalar())

    result = service.run_pending(owner_id="worker-f")

    assert store.failed[0][1] == "stale_skipped"
    assert result["results"][0]["detail"] == "stale_skipped"
    assert "sentinel-slot" not in str(store.failed)
