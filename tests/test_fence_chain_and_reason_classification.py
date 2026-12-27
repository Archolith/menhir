"""Offline fence-chain and fence-reason classification tests (no Neo4j).

Covers ``_find_fence_exception`` chain/group walking, the permanent/transient/unknown
fence-reason table shared by ``fence_reason_class``, ``classify_enrichment_failure``
and ``persisted_failure_text``, and the ingest worker's fence branch driven through
``_process_pending_episode`` with a fake graph adapter (the harness shape used by
tests/test_erasure_p4_worker_fence.py, minus the live graph).
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.fence_reasons import (
    PERMANENT_FENCE_REASONS,
    TRANSIENT_FENCE_REASONS,
    fence_reason_class,
)
from menhir.infrastructure.publish_fence import ClaimFence, FenceLost, PublishFenced
from menhir.services import ingest_worker as iw
from menhir.services.enrichment_failures import (
    classify_enrichment_failure,
    persisted_failure_text,
)
from menhir.services.ingest_worker import IngestWorkerMixin, _find_fence_exception

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. _find_fence_exception chain walking
# ---------------------------------------------------------------------------


def test_find_fence_exception_context_only_found_and_suppressed_context_ignored() -> None:
    fence = PublishFenced("erasing_ops")
    try:
        try:
            raise fence
        except PublishFenced:
            raise RuntimeError("x")
    except RuntimeError as outer:
        assert outer.__cause__ is None
        assert outer.__context__ is fence
        assert outer.__suppress_context__ is False
        assert _find_fence_exception(outer) is fence

    suppressed = PublishFenced("erasing_ops")
    try:
        try:
            raise suppressed
        except PublishFenced:
            raise RuntimeError("x") from None
    except RuntimeError as outer:
        assert outer.__suppress_context__ is True
        assert _find_fence_exception(outer) is None


def test_find_fence_exception_inside_exception_group() -> None:
    fence = PublishFenced("erasing_ops")
    group = ExceptionGroup("g", [ValueError("v"), fence])
    assert _find_fence_exception(group) is fence


def test_find_fence_exception_nested_group_context_and_cause() -> None:
    lost = FenceLost("epoch_moved")
    try:
        try:
            raise lost
        except FenceLost:
            raise RuntimeError("wrapped")
    except RuntimeError as wrapped:
        assert wrapped.__context__ is lost
        group = ExceptionGroup("g", [ValueError("v"), wrapped])
        assert _find_fence_exception(group) is lost

    fence = PublishFenced("uuid_not_reserved")
    inner_group = ExceptionGroup("g", [ValueError("v"), fence])
    outer = RuntimeError("outer")
    outer.__cause__ = inner_group
    assert _find_fence_exception(outer) is fence


def test_find_fence_exception_cycle_without_fence_terminates() -> None:
    a = RuntimeError("a")
    b = RuntimeError("b")
    a.__cause__ = b
    b.__context__ = a
    assert _find_fence_exception(a) is None


def test_find_fence_exception_plain_unrelated_returns_none() -> None:
    assert _find_fence_exception(RuntimeError("plain")) is None
    assert _find_fence_exception(ValueError("plain")) is None


# ---------------------------------------------------------------------------
# 2. Fence-reason classification and persisted text
# ---------------------------------------------------------------------------


def test_permanent_fence_reasons_classify_manual_review() -> None:
    for reason in sorted(PERMANENT_FENCE_REASONS):
        assert fence_reason_class(reason) == "permanent"
        exc = PublishFenced(reason)
        assert classify_enrichment_failure(exc) == "manual_review"
        text = persisted_failure_text(exc)
        assert text == f"publish_fenced: {reason}"
        assert classify_enrichment_failure(text) == "manual_review"


def test_transient_and_unknown_fence_reasons_classify_retryable() -> None:
    for reason in sorted(TRANSIENT_FENCE_REASONS):
        assert fence_reason_class(reason) == "transient"
        exc = PublishFenced(reason)
        assert classify_enrichment_failure(exc) == "retryable"
        assert classify_enrichment_failure(persisted_failure_text(exc)) == "retryable"

    assert fence_reason_class("brand_new_reason") == "unknown"
    assert classify_enrichment_failure(PublishFenced("brand_new_reason")) == "retryable"
    unknown_text = persisted_failure_text(PublishFenced("brand_new_reason"))
    assert classify_enrichment_failure(unknown_text) == "retryable"

    # "timeout" is a retryable substring marker elsewhere, but as a fence reason it
    # is unknown and must be graded by the fence branch, not by substring.
    assert fence_reason_class("timeout") == "unknown"
    assert classify_enrichment_failure(PublishFenced("timeout")) == "retryable"
    assert classify_enrichment_failure(persisted_failure_text(PublishFenced("timeout"))) == "retryable"
    assert classify_enrichment_failure("publish_fenced: timeout") == "retryable"


def test_persisted_failure_text_for_uuid_not_reserved() -> None:
    text = persisted_failure_text(PublishFenced("uuid_not_reserved"))
    assert text == "publish_fenced: uuid_not_reserved"
    assert classify_enrichment_failure(text) == "manual_review"


KNOWN_UNKNOWN_FENCE_REASONS = frozenset(
    {"twin_missing", "twin_erasure_marker", "source_rederive_pending"}
)


def test_every_fence_reason_literal_in_src_is_classified_or_known_unknown() -> None:
    src_root = Path(__file__).resolve().parent.parent / "src"
    literal_pattern = re.compile(r"""\b(?:PublishFenced|FenceLost|CopyFenced)\(\s*["']([^"']+)["']\s*\)""")
    found: set[str] = set()
    for path in src_root.rglob("*.py"):
        found.update(literal_pattern.findall(path.read_text(encoding="utf-8")))

    publish_fence_text = (
        src_root / "menhir" / "infrastructure" / "publish_fence.py"
    ).read_text(encoding="utf-8")
    start = publish_fence_text.index("def _failed_check")
    end = publish_fence_text.index("\ndef ", start)
    found.update(re.findall(r"""return\s+["']([^"']+)["']""", publish_fence_text[start:end]))

    # Sanity: the enumeration must actually see the known literals, not pass vacuously.
    assert "uuid_not_reserved" in found
    assert KNOWN_UNKNOWN_FENCE_REASONS <= found

    table = PERMANENT_FENCE_REASONS | TRANSIENT_FENCE_REASONS
    unclassified = found - table - KNOWN_UNKNOWN_FENCE_REASONS
    assert not unclassified, (
        f"fence reasons raised in src but missing from the classification table: "
        f"{sorted(unclassified)} (all found: {sorted(found)})"
    )


# ---------------------------------------------------------------------------
# 3. Worker behaviour through _process_pending_episode with fakes
# ---------------------------------------------------------------------------


class _FakeBackend:
    def __init__(self) -> None:
        self.requeue_calls: list[tuple[Any, Any]] = []

    def requeue_fenced(self, claim_fence: Any, reason: Any) -> bool:
        self.requeue_calls.append((claim_fence, reason))
        return True


class _FakeAdapter:
    def __init__(self, claimed: dict[str, Any]) -> None:
        self._claimed = claimed
        self.backend = _FakeBackend()
        self.claim_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.failed_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def claim_pending_episode(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.claim_calls.append((args, kwargs))
        return dict(self._claimed)

    def mark_episode_failed(self, *args: Any, **kwargs: Any) -> bool:
        self.failed_calls.append((args, kwargs))
        return True


class _FakeSvc(IngestWorkerMixin):
    def __init__(self, adapter: _FakeAdapter) -> None:
        self.graph_adapter = adapter
        self.graphiti_client = None
        self.lifecycle_service = None
        self.llm = None
        self._worker_id = "worker-test"
        self._max_enrichment_attempts = 3
        self._context_window_retry_attempts = 3
        self._enrichment_lease_seconds = 60
        self._max_enrichment_seconds = 60
        self._failed_enrichments = 0
        self._job_llm_call_counts: dict[str, int] = {}
        self._processing_steps_total = 5
        self._processing_heartbeat_interval_s = 3600.0
        self._ready_warning_ms = 8000
        self._graphiti_add_episode_timeout_s = 300.0
        self._graphiti_episode_max_estimated_tokens = 12000
        self._canonical_self_binding_mode = "off"
        self._inferred_self_mode = "off"
        self._source_memories_enabled = False
        self._settings_record_revisions = False
        self._assistant_turns_store_only = True
        self._graphiti_replay_capture = False
        self._result_settings_sha256 = ""
        self._claim_gate_logged = False

    def _enrichment_allowed(self) -> bool:
        return True

    def _gate(self) -> None:
        return None

    def get_queue_depth(self) -> int:
        return 0

    async def _check_session_budget(self, episode_uuid: str, session_id: Any) -> None:
        return None

    async def _processing_heartbeat_loop(
        self, episode_uuid: str, stop_event: Any, claim_started_at: Any = None
    ) -> None:
        await stop_event.wait()

    async def _enqueue_pending_episode(self, episode_uuid: str) -> None:
        return None


def _claimed(**overrides: Any) -> dict[str, Any]:
    claimed: dict[str, Any] = {
        "uuid": "ep-1",
        "processing_attempts": 1,
        "processing_started_at": "STARTED-TOKEN",
        "reserved_twin_uuid": "twin-1",
        "fence_namespace_key": "ns-key",
        "session_id": "session-1",
        "source": "user",
        "user_id": "user-1",
        "turn_role": "user",
        "is_evidence_projection": False,
        "content": "hello",
    }
    claimed.update(overrides)
    return claimed


def _install_steps(monkeypatch: pytest.MonkeyPatch, extraction: Any) -> None:
    async def _embed(ctx: Any) -> None:
        return None

    async def _finalize_from_link(ctx: Any) -> bool:
        return False

    async def _run_preflight_rejection(ctx: Any) -> bool:
        return False

    monkeypatch.setattr(iw, "EnrichmentContext", lambda **kw: SimpleNamespace(failure_text_epoch=None, **kw))
    monkeypatch.setattr(iw, "embed_episode_content", _embed)
    monkeypatch.setattr(iw, "finalize_from_link", _finalize_from_link)
    monkeypatch.setattr(iw, "run_preflight_rejection", _run_preflight_rejection)
    monkeypatch.setattr(iw, "run_graphiti_extraction", extraction)
    # handle_enrichment_failure is deliberately left real: it is what calls
    # mark_episode_failed with the persisted fence text and transient_requeue flag.


async def _drive(
    monkeypatch: pytest.MonkeyPatch, claimed: dict[str, Any], extraction: Any
) -> tuple[_FakeSvc, _FakeAdapter]:
    adapter = _FakeAdapter(claimed)
    svc = _FakeSvc(adapter)
    _install_steps(monkeypatch, extraction)
    await svc._process_pending_episode("ep-1")
    return svc, adapter


async def test_worker_permanent_fence_in_group_parks_without_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _extraction(ctx: Any, **kwargs: Any) -> None:
        raise ExceptionGroup(
            "g", [ValueError("v"), PublishFenced("uuid_not_reserved")]
        )

    svc, adapter = await _drive(monkeypatch, _claimed(), _extraction)

    assert adapter.backend.requeue_calls == []
    assert len(adapter.failed_calls) == 1
    args, kwargs = adapter.failed_calls[0]
    assert args[0] == "ep-1"
    assert args[1].startswith("publish_fenced: uuid_not_reserved")
    assert kwargs["transient_requeue"] is False
    assert classify_enrichment_failure(args[1]) == "manual_review"
    assert svc._failed_enrichments == 1


async def test_worker_transient_fence_via_context_requeues_without_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _extraction(ctx: Any, **kwargs: Any) -> None:
        try:
            raise PublishFenced("erasing_ops")
        except PublishFenced:
            raise RuntimeError("wrapped")

    svc, adapter = await _drive(monkeypatch, _claimed(), _extraction)

    assert adapter.failed_calls == []
    assert len(adapter.backend.requeue_calls) == 1
    claim_fence, reason = adapter.backend.requeue_calls[0]
    assert reason == "erasing_ops"
    assert isinstance(claim_fence, ClaimFence)
    assert claim_fence.q_uuid == "ep-1"
    assert claim_fence.namespace_key == "ns-key"
    assert svc._failed_enrichments == 0


async def test_worker_unknown_fence_reason_fails_retryable_without_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _extraction(ctx: Any, **kwargs: Any) -> None:
        raise PublishFenced("brand_new_reason")

    svc, adapter = await _drive(monkeypatch, _claimed(), _extraction)

    assert adapter.backend.requeue_calls == []
    assert len(adapter.failed_calls) == 1
    args, kwargs = adapter.failed_calls[0]
    assert args[0] == "ep-1"
    assert args[1].startswith("publish_fenced: brand_new_reason")
    assert kwargs["transient_requeue"] is True
    assert classify_enrichment_failure(args[1]) == "retryable"
    assert svc._failed_enrichments == 1


async def test_worker_blank_fence_namespace_key_stays_blank_not_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []

    async def _extraction(ctx: Any, **kwargs: Any) -> None:
        captured.append(ctx.claim_fence)
        return None

    svc, adapter = await _drive(
        monkeypatch, _claimed(fence_namespace_key=""), _extraction
    )

    assert len(captured) == 1
    claim_fence = captured[0]
    assert isinstance(claim_fence, ClaimFence)
    assert claim_fence.namespace_key == ""
    assert claim_fence.namespace_key != "default"
    assert claim_fence.q_uuid == "ep-1"
    assert claim_fence.reserved_twin_uuid == "twin-1"
    assert adapter.backend.requeue_calls == []
    assert adapter.failed_calls == []
