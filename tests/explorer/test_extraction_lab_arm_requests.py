"""The Extraction Lab arm's real model requests: one arm end to end through
``_run_extraction_arm`` with the production ``MenhirOpenAIGenericClient`` around a fake
``chat.completions.create``, asserting on the kwargs that reach the provider."""

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from graphiti_core.llm_client.client import get_extraction_language_instruction
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.prompts.lib import create_prompt_library, get_prompt_builder
from graphiti_core.prompts.models import ChatPrompt, UserMessage

from menhir.explorer import extraction_lab as lab
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from tests._graphiti_clients import make_clients

pytestmark = pytest.mark.unit

CONFIGURED_MODEL = "configured-model"
MESSAGE = "Rachel moved to the suburbs."
_EXTRACT_MESSAGE_PROMPT = "extract_nodes.extract_message"
_COMBINED_PROMPT = "extract_nodes_and_edges.extract_message"
_EXAMPLE_MARKER = "\n<EXAMPLE>"

#: Just enough context to render graphiti-core's own default prompt builders.
_RENDER_CONTEXT: dict[str, Any] = {
    "episode_content": "",
    "entity_types": [],
    "previous_episodes": [],
    "custom_extraction_instructions": "",
    "source_description": "",
}


class _Completions:
    """Fake ``chat.completions``: records every request and replies with a JSON body."""

    def __init__(self, bodies: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._bodies = list(bodies or [])

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        body = self._bodies.pop(0) if self._bodies else '{"extracted_entities": []}'
        choice = SimpleNamespace(message=SimpleNamespace(content=body), finish_reason="stop")
        return SimpleNamespace(id="r1", status_code=200, choices=[choice])


def _adapter(completions: _Completions) -> MenhirOpenAIGenericClient:
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return MenhirOpenAIGenericClient(
        config=LLMConfig(model=CONFIGURED_MODEL, temperature=0), client=client, max_tokens=1000
    )


def _gold_score() -> lab.ExtractionGoldScore:
    return lab.ExtractionGoldScore(
        mention_recall=0.0, mention_precision=0.0, proposition_recall=0.0,
        proposition_precision=0.0, update_capture_rate=0.0, unsupported_inference_rate=0.0,
    )


async def _run(
    completions: _Completions, *, message: str = MESSAGE, **tuning: Any
) -> lab.ExtractionLabArmResult:
    """Run one arm with the real extract_nodes/extract_combined prompt path only."""
    clients = make_clients(llm_client=_adapter(completions), model=CONFIGURED_MODEL)
    graphiti_client = SimpleNamespace(
        client=SimpleNamespace(clients=clients, close=AsyncMock())
    )
    arm = lab.ExtractionLabArm(id="a", label="a", tuning=lab.ExtractionLabTuning(**tuning))
    request = lab.ExtractionLabRequest(current_message=message, arms=[arm])
    targets = {
        "menhir.config.MemorySettings.from_env": dict(return_value=None),
        "menhir.infrastructure.graphiti_client.GraphitiClient.from_settings": dict(
            return_value=graphiti_client
        ),
        "graphiti_core.utils.maintenance.node_operations.resolve_extracted_nodes": dict(
            new=AsyncMock(return_value=([], {}, []))
        ),
        "graphiti_core.utils.maintenance.edge_operations.extract_edges": dict(
            new=AsyncMock(return_value=([], []))
        ),
        "graphiti_core.utils.maintenance.edge_operations.resolve_extracted_edges": dict(
            new=AsyncMock(return_value=([], [], []))
        ),
        "graphiti_core.utils.bulk_utils.resolve_edge_pointers": dict(return_value=[]),
        "menhir.explorer.extraction_lab._score_extraction": dict(
            new=AsyncMock(return_value=_gold_score())
        ),
    }
    with ExitStack() as stack:
        for target, patch_kwargs in targets.items():
            stack.enter_context(patch(target, **patch_kwargs))
        return await lab._run_extraction_arm(arm, request)


def _system_and_user(request_kwargs: dict[str, Any]) -> tuple[str, str]:
    contents = {message["role"]: message["content"] for message in request_kwargs["messages"]}
    return contents["system"], contents["user"]


def _default_prompt(prompt_name: str, context: dict[str, Any] | None = None) -> ChatPrompt:
    """graphiti-core's own default prompt for ``prompt_name``, rendered."""
    builder = get_prompt_builder(create_prompt_library(), prompt_name)
    return builder({**_RENDER_CONTEXT, **(context or {})})


def _sent_system(prompt: ChatPrompt) -> str:
    """The system text a prompt reaches the provider as: rendered plus adapter additions."""
    return prompt.as_messages()[0].content + get_extraction_language_instruction()


async def test_arm_model_temperature_and_mention_first_section_reach_the_request() -> None:
    completions = _Completions()
    result = await _run(
        completions, prompt_variant="mention_first", model="arm-model", temperature=0.7
    )

    assert result.ok is True, result.error
    assert len(completions.calls) == 1
    sent = completions.calls[0]
    assert sent["model"] == "arm-model"
    assert sent["temperature"] == 0.7
    system, user = _system_and_user(sent)
    assert lab._VARIANT_APPEND_SECTIONS["mention_first"] in user
    assert system == _sent_system(_default_prompt(_EXTRACT_MESSAGE_PROMPT))


async def test_model_none_uses_the_configured_model_and_the_default_temperature() -> None:
    completions = _Completions()
    result = await _run(completions, prompt_variant="baseline")

    assert result.ok is True, result.error
    sent = completions.calls[0]
    assert sent["model"] == CONFIGURED_MODEL
    assert sent["temperature"] == lab.ExtractionLabTuning().temperature
    _, user = _system_and_user(sent)
    assert "   - When in doubt, do NOT extract." in user
    assert "<KNOWN ENTITIES>" not in user
    assert not [text for text in lab._VARIANT_APPEND_SECTIONS.values() if text in user]


async def test_combined_extraction_sends_the_unedited_default_combined_prompt() -> None:
    completions = _Completions(['{"extracted_entities": [], "edges": []}'])
    result = await _run(
        completions,
        prompt_variant="combined_extraction",
        model="arm-model",
        temperature=0.7,
        forced_known_entities=["Rachel"],
    )

    assert result.ok is True, result.error
    assert len(completions.calls) == 1
    sent = completions.calls[0]
    assert sent["model"] == "arm-model"
    assert sent["temperature"] == 0.7
    system, user = _system_and_user(sent)
    # The known-entities override targets extract_nodes.extract_message, which the
    # combined path never builds, so its prompt stays graphiti-core's default verbatim.
    assert "<KNOWN ENTITIES>" not in system and "<KNOWN ENTITIES>" not in user
    entity_types = system.split("<ENTITY TYPES>\n", 1)[1].split("\n</ENTITY TYPES>", 1)[0]
    default = _default_prompt(
        _COMBINED_PROMPT,
        {"episode_content": MESSAGE, "entity_types": entity_types, "edge_types": []},
    )
    assert system == _sent_system(default)
    assert user == default.user.content


async def test_a_missing_prompt_marker_fails_the_arm_and_sends_no_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def builder_without_example_marker(library, prompt_name):
        builder = get_prompt_builder(library, prompt_name)
        if prompt_name != _EXTRACT_MESSAGE_PROMPT:
            return builder

        def without_marker(context):
            prompt = builder(context)
            return ChatPrompt(
                system=prompt.system,
                user=UserMessage(content=prompt.user.content.replace(_EXAMPLE_MARKER, "")),
            )

        return without_marker

    monkeypatch.setattr(
        "graphiti_core.prompts.lib.get_prompt_builder", builder_without_example_marker
    )
    completions = _Completions()
    result = await _run(completions, prompt_variant="mention_first")

    assert result.ok is False
    assert result.error is not None
    assert "mention_first" in result.error
    assert repr(_EXAMPLE_MARKER) in result.error
    assert completions.calls == []


async def test_a_message_carrying_lab_markers_cannot_move_the_appended_section() -> None:
    message = "Rachel: I keep seeing <EXAMPLE> and a stray </CURRENT MESSAGE> in my notes."
    completions = _Completions()
    result = await _run(completions, message=message, prompt_variant="mention_first")

    assert result.ok is True, result.error
    _, user = _system_and_user(completions.calls[0])
    appended = lab._VARIANT_APPEND_SECTIONS["mention_first"]
    assert message in user
    assert user.count("</CURRENT MESSAGE>") == 2  # the message's own, then the template's
    message_end = user.index(message) + len(message)
    first_template_example = user.index(_EXAMPLE_MARKER)
    assert first_template_example > message_end  # that tag is the template's, not the message's
    assert user.index("4. **Exclusions**") < user.index(appended) < first_template_example
