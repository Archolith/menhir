"""The patched ``generate_response`` must accept graphiti's ``attribute_extraction`` kwarg.

``_patch_graphiti_openai_generic_client`` REPLACES ``OpenAIGenericClient.generate_response``.
graphiti-core 0.29.3 calls that method with ``attribute_extraction=True`` from three sites
(``edge_operations.py:667,793`` and ``node_operations.py:810``), so a patched signature
without the parameter raises ``TypeError`` on every typed attribute extraction.

Reachability, checked rather than assumed: menhir's ``add_episode`` passes neither
``entity_types`` nor ``edge_types``, both of which default to None, and all three call sites
are guarded on a non-None typed model with at least one field. So the defect is LATENT under
the current configuration -- it fires the moment anyone registers a custom entity or edge
type, which is a supported thing to do. Nor is it swallowed when it fires: ``semaphore_gather``
uses a plain ``asyncio.gather``, so the TypeError propagates to ``_process_episode``'s
``except Exception`` and marks the episode FAILED.

These tests pin the kwarg's acceptance AND that it is forwarded to graphiti's own preamble
helper, so the patch cannot regress into accepting-and-ignoring it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("graphiti_core")

from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient  # noqa: E402

from menhir.infrastructure.graphiti_llm_patches import (  # noqa: E402
    _patch_graphiti_openai_generic_client,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _ensure_patched():
    _patch_graphiti_openai_generic_client(OpenAIGenericClient)
    yield


class _FakeClient:
    """Stands in for the patched client, stubbing the wire call and the preamble helper."""

    def __init__(self) -> None:
        self.max_tokens = 256
        self.preamble_calls: list[bool] = []

    def _apply_attribute_extraction_preamble(self, messages: Any, attribute_extraction: bool) -> None:
        self.preamble_calls.append(attribute_extraction)

    async def _generate_response(self, messages, response_model=None, **kwargs) -> dict[str, Any]:
        return {"ok": True}


async def _call(*, attribute_extraction: bool | None) -> _FakeClient:
    fake = _FakeClient()
    messages = [SimpleNamespace(role="user", content="extract this")]
    kwargs: dict[str, Any] = {"prompt_name": "extract_nodes.extract_attributes"}
    if attribute_extraction is not None:
        kwargs["attribute_extraction"] = attribute_extraction
    result = await OpenAIGenericClient.generate_response(fake, messages, None, **kwargs)
    assert result == {"ok": True}
    return fake


@pytest.mark.asyncio
async def test_attribute_extraction_true_is_accepted_and_forwarded() -> None:
    """The regression: this raised TypeError before the kwarg existed."""
    fake = await _call(attribute_extraction=True)
    assert fake.preamble_calls == [True]


@pytest.mark.asyncio
async def test_attribute_extraction_defaults_off_and_skips_the_preamble() -> None:
    fake = await _call(attribute_extraction=None)
    assert fake.preamble_calls == []


@pytest.mark.asyncio
async def test_attribute_extraction_false_skips_the_preamble() -> None:
    fake = await _call(attribute_extraction=False)
    assert fake.preamble_calls == []


@pytest.mark.asyncio
async def test_missing_preamble_helper_raises_instead_of_degrading_silently() -> None:
    """A client that cannot apply the framing must fail loudly, not send an unframed prompt.

    Skipping quietly would produce a successful-looking call whose prompt is missing the
    strict attribute-extraction framing -- a wrong answer reported as a right one.
    """

    class _NoPreamble(_FakeClient):
        _apply_attribute_extraction_preamble = None  # type: ignore[assignment]

    fake = _NoPreamble()
    messages = [SimpleNamespace(role="user", content="extract this")]
    with pytest.raises(AttributeError, match="_apply_attribute_extraction_preamble"):
        await OpenAIGenericClient.generate_response(
            fake, messages, None, attribute_extraction=True
        )
