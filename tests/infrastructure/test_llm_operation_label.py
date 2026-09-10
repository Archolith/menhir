"""Graphiti LLM calls are labelled by prompt_name.

Today every Graphiti chat call is recorded with operation="chat.completions.create", so
call accounting cannot tell edge dedupe from timestamp extraction. Graphiti passes an
explicit prompt_name on every call; the label context manager threads it into the
instrumented endpoint's usage event.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.observability import (
    _InstrumentedEndpoint,
    llm_operation_label,
    reset_llm_usage_callback,
    set_llm_usage_callback,
)

pytestmark = pytest.mark.unit


class _InnerEndpoint:
    async def create(self, *_args, **_kwargs) -> Any:
        return SimpleNamespace(choices=[])


def _wrapped() -> tuple[Any, Any]:
    inner = _InnerEndpoint()
    endpoint = _InstrumentedEndpoint(
        inner, event_type="chat", endpoint="chat.completions.create"
    )
    return endpoint, inner


@pytest.mark.asyncio
async def test_label_applied_inside_context_and_reset_outside() -> None:
    endpoint, inner = _wrapped()
    events: list[Any] = []

    token = set_llm_usage_callback(events.append)
    try:
        await endpoint.create()
        outer_operation = events[-1].operation

        with llm_operation_label("dedupe_edges.resolve_edge"):
            await endpoint.create()
        labelled_operation = events[-1].operation

        await endpoint.create()
        after_operation = events[-1].operation
    finally:
        reset_llm_usage_callback(token)

    assert outer_operation == "chat.completions.create"
    assert labelled_operation == "dedupe_edges.resolve_edge", (
        f"expected the prompt_name label inside the context manager, got "
        f"{labelled_operation!r}"
    )
    assert after_operation == "chat.completions.create", (
        "the label leaked out of its context"
    )
    assert len(events) == 6  # started+completed per physical call, three calls


@pytest.mark.asyncio
async def test_none_label_does_not_clobber_outer_label() -> None:
    endpoint, _inner = _wrapped()
    events: list[Any] = []

    token = set_llm_usage_callback(events.append)
    try:
        with llm_operation_label("extract_edges.edge"):
            with llm_operation_label(None):
                await endpoint.create()
        operation = events[-1].operation
    finally:
        reset_llm_usage_callback(token)

    assert operation == "extract_edges.edge"
