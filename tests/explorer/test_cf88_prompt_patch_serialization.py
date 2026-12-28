"""CF-88: concurrent Extraction Lab arms must not see each other's prompt or model.

On graphiti-core 1.0.1 every request takes its model id, prompt builder and prompt
override from ``clients.llm_runtime``. A lab arm that edited shared prompt or model
state (the old process-global patching approach) would, while another arm awaited its
LLM call, silently run the other arm's model or prompt and still return a plausible
result -- no error, only corrupted measurements. Each arm therefore gets its own
``GraphitiClients`` with its own ``LLMRuntime`` over its own model client; no lock and
no shared state remain to serialize.

This test constructs the interleaving rather than asserting an implementation detail:
three arms run concurrently through the real ``extract_nodes`` request path, each fake
model client holds its request open until all three have arrived (proving overlap), and
every request is checked for exactly its own arm's model id and prompt text.
"""

import asyncio
from contextlib import ExitStack
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from graphiti_core.graphiti_types import GraphitiClients
from graphiti_core.llm_client.config import ModelSize
from graphiti_core.prompts.lib import create_prompt_library, get_prompt_builder
from graphiti_core.prompts.models import Message
from pydantic import BaseModel

from menhir.explorer import extraction_lab as lab
from menhir.explorer.extraction_lab import _VARIANT_APPEND_SECTIONS
from tests._graphiti_clients import FakeLLMClient, make_clients

pytestmark = pytest.mark.unit

CONFIGURED_MODEL = "configured-default-model"
MESSAGE = "Rachel moved back to the suburbs."
WHEN_IN_DOUBT_LINE = "   - When in doubt, do NOT extract."
_RESPONSE_SCHEMA_SEPARATOR = "\n\nRespond with a JSON object in the following format:"

#: Which arm is calling ``GraphitiClient.from_settings``; asyncio.to_thread copies the
#: task's context, so the worker thread sees its own arm even while others run.
_CURRENT_ARM: ContextVar[str] = ContextVar("cf88_extraction_lab_arm")


class _OverlapBarrier:
    """Holds every arm's LLM request until all arms are inside it at once."""

    def __init__(self, parties: int) -> None:
        self.parties = parties
        self.in_flight = 0
        self.peak_in_flight = 0
        self._all_arrived = asyncio.Event()

    async def hold(self) -> None:
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        if self.in_flight == self.parties:
            self._all_arrived.set()
        try:
            await self._all_arrived.wait()
        finally:
            self.in_flight -= 1


class _OverlappingFakeLLMClient(FakeLLMClient):
    """Stays in flight until every arm's request has arrived, then replies."""

    def __init__(self, barrier: _OverlapBarrier, *, model: str) -> None:
        super().__init__({"extracted_entities": []}, model=model)
        self._barrier = barrier

    async def _generate_response(
        self,
        messages: list[Message],
        response_model: type[BaseModel] | None = None,
        max_tokens: int = 0,
        model_size: ModelSize = ModelSize.medium,
        *,
        model: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        await self._barrier.hold()
        return await super()._generate_response(
            messages, response_model, max_tokens, model_size, model=model, **kwargs
        )


def _make_arm(arm_id: str, variant: str, model: str | None) -> lab.ExtractionLabArm:
    return lab.ExtractionLabArm(
        id=arm_id,
        label=arm_id,
        tuning=lab.ExtractionLabTuning(prompt_variant=variant, model=model),
    )


def _make_request(arm: lab.ExtractionLabArm) -> lab.ExtractionLabRequest:
    return lab.ExtractionLabRequest(current_message=MESSAGE, arms=[arm])


def _patch_stack(clients_by_arm: dict[str, GraphitiClients]) -> ExitStack:
    """Stub every maintenance step except ``extract_nodes``, which must run for real."""

    def from_settings(_settings: object) -> SimpleNamespace:
        return SimpleNamespace(
            client=SimpleNamespace(
                clients=clients_by_arm[_CURRENT_ARM.get()], close=AsyncMock()
            )
        )

    stack = ExitStack()
    stack.enter_context(patch("menhir.config.MemorySettings.from_env", return_value=None))
    stack.enter_context(
        patch(
            "menhir.infrastructure.graphiti_client.GraphitiClient.from_settings",
            side_effect=from_settings,
        )
    )
    stack.enter_context(
        patch(
            "graphiti_core.utils.maintenance.node_operations.resolve_extracted_nodes",
            new=AsyncMock(return_value=([], {}, [])),
        )
    )
    stack.enter_context(
        patch(
            "graphiti_core.utils.maintenance.edge_operations.extract_edges",
            new=AsyncMock(return_value=([], [])),
        )
    )
    stack.enter_context(
        patch(
            "graphiti_core.utils.maintenance.edge_operations.resolve_extracted_edges",
            new=AsyncMock(return_value=([], [], [])),
        )
    )
    stack.enter_context(
        patch(
            "graphiti_core.utils.bulk_utils.resolve_edge_pointers",
            return_value=[],
        )
    )
    stack.enter_context(
        patch(
            "menhir.explorer.extraction_lab._score_extraction",
            new=AsyncMock(
                return_value=lab.ExtractionGoldScore(
                    mention_recall=0.0,
                    mention_precision=0.0,
                    proposition_recall=0.0,
                    proposition_precision=0.0,
                    update_capture_rate=0.0,
                    unsupported_inference_rate=0.0,
                )
            ),
        )
    )
    return stack


async def _run_arm(arm: lab.ExtractionLabArm) -> lab.ExtractionLabArmResult:
    token = _CURRENT_ARM.set(arm.id)
    try:
        return await lab._run_extraction_arm(arm, _make_request(arm))
    finally:
        _CURRENT_ARM.reset(token)


def _user_text(call: dict[str, Any]) -> str:
    return next(message.content for message in call["messages"] if message.role == "user")


def _entity_types_block(prompt_text: str) -> str:
    start_marker = "<ENTITY TYPES>\n"
    end_marker = "\n</ENTITY TYPES>"
    start = prompt_text.index(start_marker) + len(start_marker)
    return prompt_text[start:prompt_text.index(end_marker)]


def _default_extract_message_user(entity_types_block: str) -> str:
    builder = get_prompt_builder(
        create_prompt_library(), "extract_nodes.extract_message"
    )
    context = {
        "episode_content": MESSAGE,
        "previous_episodes": [],
        "entity_types": entity_types_block,
        "custom_extraction_instructions": "",
    }
    return builder(context).user.content


class TestConcurrentInterleaving:
    async def test_three_overlapping_arms_each_keep_their_own_model_and_prompt(self):
        barrier = _OverlapBarrier(3)
        mention_first = _make_arm("arm-mention", "mention_first", "model-mention-first")
        minus = _make_arm("arm-minus", "minus_when_in_doubt", "model-minus")
        baseline = _make_arm("arm-baseline", "baseline", None)

        fakes = {
            mention_first.id: _OverlappingFakeLLMClient(barrier, model=CONFIGURED_MODEL),
            minus.id: _OverlappingFakeLLMClient(barrier, model=CONFIGURED_MODEL),
            baseline.id: _OverlappingFakeLLMClient(barrier, model=CONFIGURED_MODEL),
        }
        clients = {
            arm_id: make_clients(fake, model=CONFIGURED_MODEL)
            for arm_id, fake in fakes.items()
        }

        with _patch_stack(clients):
            mention_result, minus_result, baseline_result = await asyncio.gather(
                _run_arm(mention_first), _run_arm(minus), _run_arm(baseline)
            )

        assert mention_result.ok is True, mention_result.error
        assert minus_result.ok is True, minus_result.error
        assert baseline_result.ok is True, baseline_result.error

        # All three requests were inside their model clients at the same time.
        assert barrier.peak_in_flight == 3

        for arm_id, fake in fakes.items():
            assert len(fake.calls) == 1, arm_id

        mention_call = fakes[mention_first.id].calls[0]
        minus_call = fakes[minus.id].calls[0]
        baseline_call = fakes[baseline.id].calls[0]
        mention_text = _user_text(mention_call)
        minus_text = _user_text(minus_call)
        baseline_text = _user_text(baseline_call)

        mention_section = _VARIANT_APPEND_SECTIONS["mention_first"]
        mention_heading = mention_section.splitlines()[0]

        assert mention_call["model"] == "model-mention-first"
        assert mention_heading in mention_text
        assert WHEN_IN_DOUBT_LINE in mention_text  # never received minus's removal

        assert minus_call["model"] == "model-minus"
        assert "When in doubt, do NOT extract." not in minus_text
        assert mention_heading not in minus_text

        assert baseline_call["model"] == CONFIGURED_MODEL
        baseline_unedited = baseline_text.split(_RESPONSE_SCHEMA_SEPARATOR, 1)[0]
        assert WHEN_IN_DOUBT_LINE in baseline_unedited
        assert baseline_unedited == _default_extract_message_user(
            _entity_types_block(baseline_unedited)
        )
        assert mention_heading not in baseline_text
        for section in _VARIANT_APPEND_SECTIONS.values():
            assert section not in baseline_text
