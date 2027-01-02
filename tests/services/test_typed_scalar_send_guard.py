"""Send-guard tests for typed-scalar perception: a 429 retry checks the fence before it sends.

The fake LLM and embedder send the way the real sync seams do, through
``call_with_rate_limit_backoff``, and the erase fence moves during the attempt. Only one attempt
may be sent, and the caller must see the exception the up-front check raises (``CopyFenced``),
not the guard's ``SendRefused``, which write-time persistence would swallow.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from menhir.infrastructure.openai_rate_limit import call_with_rate_limit_backoff
from menhir.infrastructure.publish_fence import CopyFenced, GateFence
from menhir.infrastructure.send_guard import SendRefused, guarded_by
from menhir.services.seam_types import Embed, LlmComplete
from menhir.services.typed_scalar_service import TypedScalarPerceptionService

pytestmark = pytest.mark.unit

_REQ = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
_EPISODE = SimpleNamespace(uuid="ep-1", content="I wake at 07:30.")
_ROWS = [
    {"episode": 0, "subject": "my cat", "attribute": "wake", "scope": "",
     "value_kind": "clock_time", "unit": "", "operation": "absolute", "value": "07:30",
     "when": "2026-07-01", "stated_span": "I wake at 07:30"},
]


def _rate_limit() -> openai.RateLimitError:
    response = httpx.Response(429, headers={"retry-after-ms": "1"}, request=_REQ)
    return openai.RateLimitError("429", response=response, body={"code": "rate_limit_exceeded"})


def _no_sleep(_seconds: float) -> None:
    return None


class _Fence:
    """The namespace gate the fake adapter reports; an erase or a move starts it failing."""

    def __init__(self) -> None:
        self.epoch = 0
        self.erasing_ops = 0

    def erase(self) -> None:
        self.erasing_ops = 1

    def move_epoch(self) -> None:
        self.epoch += 1


class _Adapter:
    """The adapter surface perception uses; records nothing, reads the shared fence."""

    def __init__(self, fence: _Fence) -> None:
        self._fence = fence
        self.recorded: list[Any] = []

    def activate_scalar_state(self) -> dict[str, Any]:
        return {"queries_executed": 3}

    def scalar_state_schema_ready(self) -> bool:
        return True

    def read_gate_fence(self, namespace: str | None) -> GateFence:
        return GateFence(epoch=self._fence.epoch, erasing_ops=self._fence.erasing_ops)

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, Any]]:
        return [{"uuid": "ent-cat", "name": "my cat"}]

    def record_typed_assertion(self, assertion: Any, *, read_epoch: int) -> dict[str, Any]:
        self.recorded.append(assertion)
        return {
            "assertion_id": f"a{len(self.recorded)}", "binding_pending": False, "created": True,
        }

    def mark_projection_complete(self, assertion_ids: list[str]) -> int:
        return len(assertion_ids)


class _StateService:
    def __init__(self) -> None:
        self.rebuilt: list[str] = []

    def rebuild_scalar_state(
        self, subject_uuid: str, *, namespace: str | None = None, as_of: Any = None,
    ) -> dict[str, Any]:
        self.rebuilt.append(subject_uuid)
        return {"subject_uuid": subject_uuid, "written": 1}


def _llm(
    sent: list[int], move: Callable[[], None], *, before_send: bool = False,
    fail_once: bool = False,
) -> LlmComplete:
    """An LLM seam sending through the real sync backoff; one 429 at most."""

    def complete(system: str, user: str) -> str:
        if before_send:
            move()

        def send() -> str:
            sent.append(1)
            if fail_once and len(sent) == 1:
                move()
                raise _rate_limit()
            return json.dumps(_ROWS)

        return call_with_rate_limit_backoff(send, label="typed_scalar_llm", sleep=_no_sleep)

    return complete


def _embed(sent: list[int], move: Callable[[], None]) -> Embed:
    """An embedder sending through the real sync backoff; a 429 once, with the fence moved."""

    def embed(text: str) -> list[float] | None:
        def send() -> list[float] | None:
            sent.append(1)
            move()
            raise _rate_limit()

        return call_with_rate_limit_backoff(send, label="typed_scalar_embed", sleep=_no_sleep)

    return embed


def _service(fence: _Fence, **kwargs: Any) -> TypedScalarPerceptionService:
    return TypedScalarPerceptionService(_Adapter(fence), _StateService(), **kwargs)


# --------------------------------------------------------------------------- the guard itself


def test_guarded_by_re_raises_the_check_exception() -> None:
    fenced = CopyFenced("erasing_ops")

    def check() -> None:
        raise fenced

    with pytest.raises(CopyFenced) as exc_info, guarded_by(check, CopyFenced):
        raise SendRefused("send_check_failed") from fenced

    assert exc_info.value is fenced


def test_guarded_by_keeps_a_failed_check_a_refusal() -> None:
    """A database fault in the check must not look like a failed model call to the caller."""
    with pytest.raises(SendRefused) as exc_info, guarded_by(lambda: None, CopyFenced):
        raise SendRefused("send_check_failed") from ConnectionError("graph down")

    assert exc_info.value.reason == "send_check_failed"


def test_guarded_by_propagates_a_refusal_without_a_cause() -> None:
    def check() -> None:
        raise SendRefused("erase_in_progress")

    with pytest.raises(SendRefused) as exc_info, guarded_by(check):
        raise SendRefused("erase_in_progress")

    assert exc_info.value.reason == "erase_in_progress"


def test_guarded_by_accepts_no_check() -> None:
    with guarded_by(None):
        pass


# --------------------------------------------------------------------------- the LLM send


@pytest.mark.parametrize("moved", ["erase", "move_epoch"])
def test_the_first_llm_attempt_is_refused_when_the_fence_moves_before_it(moved: str) -> None:
    fence, sent = _Fence(), []
    move = fence.erase if moved == "erase" else fence.move_epoch

    with pytest.raises(CopyFenced) as exc_info:
        _service(fence).perceive_and_persist(
            [_EPISODE], _llm(sent, move, before_send=True), read_epoch=0, k=1, threshold=1.0,
            namespace="ns")

    assert exc_info.value.reason == ("erasing_ops" if moved == "erase" else "epoch_moved")
    assert sent == []


@pytest.mark.parametrize("moved", ["erase", "move_epoch"])
def test_a_429_llm_retry_is_refused_and_the_fence_refusal_reaches_the_caller(moved: str) -> None:
    fence, sent = _Fence(), []
    move = fence.erase if moved == "erase" else fence.move_epoch

    with pytest.raises(CopyFenced) as exc_info:
        _service(fence).perceive_and_persist(
            [_EPISODE], _llm(sent, move, fail_once=True), read_epoch=0, k=1, threshold=1.0,
            namespace="ns")

    assert exc_info.value.reason == ("erasing_ops" if moved == "erase" else "epoch_moved")
    assert len(sent) == 1


# --------------------------------------------------------------------------- the embed send


def test_a_429_embed_retry_is_refused_and_persistence_re_raises_it() -> None:
    fence, sent = _Fence(), []
    service = _service(fence, embed=_embed(sent, fence.erase), embed_version="0.1.0")

    with pytest.raises(CopyFenced) as exc_info:
        service.perceive_and_persist(
            [_EPISODE], _llm([], fence.erase), read_epoch=0, k=1, threshold=1.0, namespace="ns")

    assert exc_info.value.reason == "erasing_ops"
    assert len(sent) == 1
