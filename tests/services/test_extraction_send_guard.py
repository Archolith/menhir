"""Send-guard tests for extraction: once the guard refuses, nothing reaches the provider.

The worker is driven through the real ``run_graphiti_extraction`` and the real
``add_episode_with_timeout``; only the graph adapter and the Graphiti client are fakes, and the
fake client sends the way the real one does — through ``acall_with_rate_limit_backoff``, which is
what runs the bound guard.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.openai_rate_limit import acall_with_rate_limit_backoff
from menhir.infrastructure.publish_fence import FenceLost
from menhir.services import ingest_worker as iw
from menhir.services.ingest_worker import IngestWorkerMixin

pytestmark = pytest.mark.unit


class _FakeBackend:
    """``fence_checks`` is the outcome of each ``check_publish_fence`` call in order."""

    def __init__(self, fence_checks: list[BaseException | None]) -> None:
        self._fence_checks = list(fence_checks)
        self.requeue_calls: list[tuple[Any, Any]] = []

    def read_gate_fence(self, _key: str) -> SimpleNamespace:
        return SimpleNamespace(erasing_ops=0, epoch=0)

    def check_publish_fence(self, claim: Any, gate: Any) -> None:
        failure = self._fence_checks.pop(0) if self._fence_checks else None
        if failure is not None:
            raise failure

    def requeue_fenced(self, claim_fence: Any, reason: Any) -> bool:
        self.requeue_calls.append((claim_fence, reason))
        return True


class _FakeAdapter:
    def __init__(
        self, claimed: dict[str, Any], fence_checks: list[BaseException | None]
    ) -> None:
        self._claimed = claimed
        self.backend = _FakeBackend(fence_checks)
        self.failed_calls: list[tuple[Any, ...]] = []

    def claim_pending_episode(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return dict(self._claimed)

    def update_episode_processing(self, *args: Any, **kwargs: Any) -> bool:
        return True

    def mark_episode_failed(self, *args: Any, **kwargs: Any) -> bool:
        self.failed_calls.append(args)
        return True


class _FakeGraphiti:
    def __init__(self, sent: list[str]) -> None:
        self._sent = sent

    async def add_episode(self, **kwargs: Any) -> Any:
        async def _send() -> Any:
            self._sent.append(kwargs["episode_body"])
            return SimpleNamespace(
                episode=SimpleNamespace(uuid="twin-1"), nodes=[], edges=[], episodic_edges=[]
            )

        return await acall_with_rate_limit_backoff(_send, label="graphiti.add_episode")


class _FakeSvc(IngestWorkerMixin):
    def __init__(self, adapter: _FakeAdapter, graphiti_client: Any) -> None:
        self.graph_adapter = adapter
        self.graphiti_client = graphiti_client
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

    def _gate(self) -> Any:
        from menhir.services.ingest_gate import IngestGate

        return IngestGate(1)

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


def _claimed() -> dict[str, Any]:
    return {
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


async def _drive_worker(
    monkeypatch: pytest.MonkeyPatch, fence_checks: list[BaseException | None]
) -> tuple[_FakeAdapter, list[str]]:
    sent: list[str] = []
    adapter = _FakeAdapter(_claimed(), fence_checks)
    svc = _FakeSvc(adapter, _FakeGraphiti(sent))

    async def _skips(ctx: Any) -> bool:
        return False

    monkeypatch.setattr(iw, "finalize_from_link", _skips)
    monkeypatch.setattr(iw, "run_preflight_rejection", _skips)
    await svc._process_pending_episode("ep-1")
    return adapter, sent


async def test_fence_lost_at_the_send_requeues_without_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # First check is the pre-extraction fence check; the second is the one the send guard runs.
    adapter, sent = await _drive_worker(monkeypatch, [None, FenceLost("epoch_moved")])

    assert sent == []
    assert [reason for _fence, reason in adapter.backend.requeue_calls] == ["epoch_moved"]
    assert adapter.failed_calls == []


async def test_fence_check_failure_at_the_send_requeues_as_send_check_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, sent = await _drive_worker(monkeypatch, [None, RuntimeError("fence read failed")])

    assert sent == []
    assert [reason for _fence, reason in adapter.backend.requeue_calls] == ["send_check_failed"]
    assert adapter.failed_calls == []


@pytest.mark.asyncio
async def test_embed_step_sends_nothing_when_the_episode_is_unreadable() -> None:
    from menhir.services.enrichment_steps_extraction import embed_episode_content

    sent: list[str] = []
    written: list[tuple[Any, ...]] = []

    class _Embedder:
        async def embed_query(self, text: str) -> list[float]:
            async def _send() -> list[float]:
                sent.append(text)
                return [0.1, 0.2]

            return await acall_with_rate_limit_backoff(_send, label="embedder.embed_query")

    class _Adapter:
        def episode_has_content_embedding(self, *args: Any, **kwargs: Any) -> bool:
            return False

        def readable_ids(self, ids: list[str], *, since: Any) -> set[str]:
            return set()

        def set_episode_content_embedding(self, *args: Any, **kwargs: Any) -> None:
            written.append(args)

    ctx = SimpleNamespace(
        episode_uuid="ep-1",
        claimed={"uuid": "ep-1", "content": "hello"},
        source_memories_enabled=True,
        graphiti_client=_Embedder(),
        graph_adapter=_Adapter(),
    )

    await embed_episode_content(ctx)

    assert sent == []
    assert written == []
