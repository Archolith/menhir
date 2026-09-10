"""Stable per-episode provider routing key (plan item 1.5).

OpenRouter derives a sticky-routing key by hashing the request messages when the caller
supplies none. Every Graphiti call for one episode sends different messages, so each hashes
differently and may land on a different provider endpoint -- none holding the prefix cache
the previous call just warmed. A stable per-episode `session_id` pins them to one endpoint.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("graphiti_core")

from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient  # noqa: E402

from menhir.infrastructure.graphiti_helpers import (  # noqa: E402
    current_graphiti_session_key,
    derive_graphiti_session_key,
    graphiti_session_key,
)
from menhir.infrastructure.graphiti_llm_patches import (  # noqa: E402
    _patch_graphiti_openai_generic_client,
)

pytestmark = pytest.mark.unit

EPISODE = "episode-uuid-1234"


@pytest.fixture(autouse=True)
def _ensure_patched():
    _patch_graphiti_openai_generic_client(OpenAIGenericClient)
    yield


# --------------------------------------------------------------------------------------
# Key derivation
# --------------------------------------------------------------------------------------

def test_key_is_opaque_and_stable() -> None:
    key = derive_graphiti_session_key(EPISODE)
    assert key == derive_graphiti_session_key(EPISODE), "must be stable across calls"
    assert EPISODE not in key, "the raw identifier must not survive into a third-party log"
    assert len(key) <= 256


def test_distinct_episodes_get_distinct_keys() -> None:
    assert derive_graphiti_session_key("a") != derive_graphiti_session_key("b")


def test_empty_key_is_a_noop_and_preserves_an_outer_binding() -> None:
    with graphiti_session_key("outer"):
        with graphiti_session_key(None):
            assert current_graphiti_session_key() == "outer"
        with graphiti_session_key(""):
            assert current_graphiti_session_key() == "outer"
    assert current_graphiti_session_key() is None


def test_oversized_key_raises_rather_than_truncating() -> None:
    """Truncating would collide with any episode sharing the prefix -- worse than no routing."""
    with pytest.raises(ValueError, match="256"):
        with graphiti_session_key("x" * 257):
            pass


# --------------------------------------------------------------------------------------
# Wire behaviour
# --------------------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, base_url: str) -> None:
        self.model = "m"
        self.small_model = None
        self.temperature = 0.0
        self.max_tokens = 256
        self.calls: list[dict[str, Any]] = []
        self.base_url = base_url

        async def create(**kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return SimpleNamespace(
                status_code=200, id="fake",
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            )

        self.client = SimpleNamespace(
            base_url=base_url,
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        )

    def _clean_input(self, content: Any) -> str:
        return str(content)


async def _call(fake: _FakeClient) -> dict[str, Any]:
    messages = [SimpleNamespace(role="user", content="extract this")]
    await OpenAIGenericClient._generate_response(fake, messages, None, max_tokens=32)
    assert len(fake.calls) == 1
    return fake.calls[0]


@pytest.mark.asyncio
async def test_openrouter_request_carries_the_bound_key() -> None:
    fake = _FakeClient("https://openrouter.ai/api/v1")
    with graphiti_session_key(derive_graphiti_session_key(EPISODE)):
        sent = await _call(fake)
    assert sent["extra_body"]["session_id"] == derive_graphiti_session_key(EPISODE)


@pytest.mark.asyncio
async def test_no_key_bound_sends_an_unchanged_request() -> None:
    fake = _FakeClient("https://openrouter.ai/api/v1")
    sent = await _call(fake)
    assert "session_id" not in (sent.get("extra_body") or {})


@pytest.mark.asyncio
async def test_non_openrouter_endpoint_is_not_sent_the_field() -> None:
    """`session_id` is OpenRouter's vocabulary; api.openai.com rejects unknown body fields."""
    fake = _FakeClient("https://api.openai.com/v1")
    with graphiti_session_key(derive_graphiti_session_key(EPISODE)):
        sent = await _call(fake)
    assert "session_id" not in (sent.get("extra_body") or {})


@pytest.mark.asyncio
async def test_session_key_does_not_clobber_reasoning_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both features write extra_body. An assignment would silently re-enable reasoning."""
    monkeypatch.setenv("MENHIR_GRAPHITI_DISABLE_REASONING", "1")
    fake = _FakeClient("https://openrouter.ai/api/v1")
    with graphiti_session_key(derive_graphiti_session_key(EPISODE)):
        sent = await _call(fake)
    assert sent["extra_body"]["reasoning"] == {"enabled": False}
    assert sent["extra_body"]["session_id"] == derive_graphiti_session_key(EPISODE)
