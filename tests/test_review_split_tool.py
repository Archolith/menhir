"""Contract tests for the operator review_split MCP tool."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.request_context import bind_request_tier, reset_request_tier
from menhir.mcp.contracts import assert_tool_scopes_declared, validate_tool_metadata
from menhir.mcp.tools.ingest.review_split import ReviewSplitTool, review_split
from tests.mcp.error_contract import error_of, text_of


def _tool(backend: MagicMock) -> ReviewSplitTool:
    tool = ReviewSplitTool()
    tool.get_backend = MagicMock(return_value=backend)
    return tool


def _backend(**result) -> MagicMock:
    backend = MagicMock()
    backend.decide_split_suggestion = AsyncMock(
        return_value=result or {"status": "not_found"}
    )
    return backend


def test_metadata_declares_operator_namespaced_non_destructive() -> None:
    assert ReviewSplitTool.name == "review_split"
    assert ReviewSplitTool.title == "Review Split"
    assert ReviewSplitTool.required_tier == "operator"
    assert ReviewSplitTool.oauth_scopes == ("menhir:admin",)
    assert ReviewSplitTool.destructive_hint is False
    assert ReviewSplitTool.read_only_hint is False
    assert ReviewSplitTool.open_world_hint is False
    assert_tool_scopes_declared([ReviewSplitTool])
    validate_tool_metadata([ReviewSplitTool])


def test_description_says_it_cannot_split_yet() -> None:
    assert "cannot split an entity yet" in ReviewSplitTool.description
    assert "same_person" in ReviewSplitTool.description
    assert "clear" in ReviewSplitTool.description


@pytest.mark.asyncio
async def test_invalid_decision_is_refused_before_any_backend_call() -> None:
    backend = _backend()
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="split"
    )
    error_of(result, code="invalid_argument")
    assert "Invalid decision 'split'" in text_of(result)
    backend.decide_split_suggestion.assert_not_called()


@pytest.mark.asyncio
async def test_blank_entity_uuid_is_refused() -> None:
    result = await _tool(_backend()).execute(
        entity_uuid=" ", conflict_key="k", decision="same_person"
    )
    error_of(result, code="invalid_argument")
    assert "Both entity_uuid and conflict_key are required." in text_of(result)


@pytest.mark.asyncio
async def test_blank_conflict_key_is_refused() -> None:
    result = await _tool(_backend()).execute(
        entity_uuid="e", conflict_key="", decision="same_person"
    )
    error_of(result, code="invalid_argument")
    assert "Both entity_uuid and conflict_key are required." in text_of(result)


@pytest.mark.asyncio
async def test_decision_is_stripped_and_lowered() -> None:
    backend = _backend(status="recorded", entity_uuid="e", conflict_key="k")
    out = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="  SAME_PERSON "
    )
    assert "Nothing was split." in out
    assert backend.decide_split_suggestion.await_args.kwargs["decision"] == "same_person"


@pytest.mark.asyncio
async def test_same_person_reports_the_record_and_that_nothing_was_split() -> None:
    backend = _backend(status="recorded", entity_uuid="e", conflict_key="k")
    out = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    assert isinstance(out, str)
    assert (
        "Recorded that e is one person for k; this suggestion will no longer be listed. "
        "Nothing was split." == out
    )


@pytest.mark.asyncio
async def test_clear_reports_the_record_was_removed() -> None:
    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k")
    out = await _tool(backend).execute(entity_uuid="e", conflict_key="k", decision="clear")
    assert "Cleared the stored same_person record" in out
    assert "entity=e conflict=k" in out
    assert "listed again" in out


@pytest.mark.asyncio
async def test_clear_with_removed_false_says_no_stored_record() -> None:
    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k", removed=False)
    out = await _tool(backend).execute(entity_uuid="e", conflict_key="k", decision="clear")
    assert "No stored same_person record" in out
    assert "Cleared the stored same_person record" not in out
    assert "listed again" in out


@pytest.mark.asyncio
async def test_clear_with_removed_true_keeps_the_cleared_wording() -> None:
    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k", removed=True)
    out = await _tool(backend).execute(entity_uuid="e", conflict_key="k", decision="clear")
    assert "Cleared the stored same_person record" in out
    assert "No stored same_person record" not in out


@pytest.mark.asyncio
async def test_no_suggestion_refusal_has_a_stable_code() -> None:
    backend = _backend(
        status="refused", reason="no_suggestion", entity_uuid="e", conflict_key="k"
    )
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="no_suggestion")
    assert "No current split suggestion for entity=e conflict=k" in text_of(result)


@pytest.mark.asyncio
async def test_not_found_refusal_has_a_stable_code() -> None:
    backend = _backend(status="refused", reason="not_found", entity_uuid="e", conflict_key="k")
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="not_found")
    assert "No visible person entity" in text_of(result)


@pytest.mark.asyncio
async def test_invalid_decision_status_maps_to_invalid_argument() -> None:
    backend = _backend(
        status="refused", reason="invalid_decision", entity_uuid="e", conflict_key="k"
    )
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="invalid_argument")
    assert "use 'same_person' or 'clear'" in text_of(result)


@pytest.mark.asyncio
async def test_unknown_reason_is_coded_by_the_reason() -> None:
    backend = _backend(
        status="refused", reason="store_unavailable", entity_uuid="e", conflict_key="k"
    )
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="store_unavailable")
    assert "Refused entity=e conflict=k: store_unavailable." in text_of(result)


@pytest.mark.asyncio
async def test_non_dict_backend_result_is_refused() -> None:
    backend = MagicMock()
    backend.decide_split_suggestion = AsyncMock(return_value="not a dict")
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="refused")


@pytest.mark.asyncio
async def test_readonly_caller_is_refused(monkeypatch) -> None:
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_request_tier", lambda: "readonly")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_request_tier", lambda: "readonly")
    backend = _backend(status="recorded", entity_uuid="e", conflict_key="k")
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person"
    )
    error_of(result, code="access_denied")
    assert "cannot invoke" in text_of(result)
    backend.decide_split_suggestion.assert_not_called()


@pytest.mark.asyncio
async def test_module_wrapper_delegates(monkeypatch) -> None:
    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k")
    monkeypatch.setattr(ReviewSplitTool, "get_backend", lambda self: backend)
    out = await review_split("e", "k", "clear")
    assert "Cleared the stored same_person record" in out


# ---------------------------------------------------------------------------
# Namespace: the client pin reaches the op, and the client sends it only when set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_namespace_is_passed_only_when_scoped() -> None:
    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k")
    await _tool(backend).execute(entity_uuid="e", conflict_key="k", decision="clear")
    await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="clear", namespace="tenant-a"
    )
    calls = backend.decide_split_suggestion.await_args_list
    assert calls[0].args == ("e", "k") and calls[0].kwargs == {"decision": "clear"}
    assert calls[1].args == ("e", "k")
    assert calls[1].kwargs == {"decision": "clear", "namespace": "tenant-a"}


@pytest.mark.asyncio
async def test_pinned_caller_pins_the_op_namespace(monkeypatch) -> None:
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: "tenant-a")
    assert (
        ReviewSplitTool()._apply_pinned_namespace({"namespace": "tenant-b"})["namespace"]
        == "tenant-a"
    )
    assert ReviewSplitTool()._apply_pinned_namespace({})["namespace"] == "tenant-a"

    backend = _backend(status="cleared", entity_uuid="e", conflict_key="k")
    monkeypatch.setattr(ReviewSplitTool, "get_backend", lambda self: backend)
    # Operator tier so the pin, not the tier gate, is what is exercised.
    token = bind_request_tier("operator")
    try:
        await ReviewSplitTool().execute(
            entity_uuid="e", conflict_key="k", decision="clear", namespace="tenant-b"
        )
    finally:
        reset_request_tier(token)
    assert backend.decide_split_suggestion.await_args.kwargs["namespace"] == "tenant-a"
