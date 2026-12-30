"""Contract tests for the operator review_split MCP tool."""

from __future__ import annotations

import inspect
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.request_context import bind_request_tier, reset_request_tier
from menhir.domain import entity_split as es
from menhir.mcp.contracts import (
    ToolScope,
    assert_tool_scopes_declared,
    validate_tool_metadata,
)
from menhir.mcp.tools.ingest.review_split import ReviewSplitTool, review_split
from menhir.services import entity_split_service as split_service
from menhir.services import split_coordinator
from tests.mcp.error_contract import error_of, text_of

#: Every refusal code the split coordinator, its domain and its service can carry.
COORDINATOR_CODES = tuple(dict.fromkeys([
    es.NOT_FOUND, es.NOT_ELIGIBLE, es.INVALID_NAME, es.NO_EPISODES,
    es.EPISODE_NOT_LINKED, es.ALL_EPISODES, es.TOO_MANY, es.EMBEDDING_UNAVAILABLE,
    es.CHANGED, es.UNDO_BLOCKED,
    split_coordinator.BAN_NOT_RECORDED, split_coordinator.PREPARE_FAILED,
    split_coordinator.ALREADY_UNDONE, split_coordinator.NOT_COMMITTED,
    split_coordinator.INVALID_SNAPSHOT, split_coordinator.SNAPSHOT_TOO_LARGE,
    split_coordinator.UNMERGE_IN_PROGRESS,
    split_service.OP_ID_REQUIRED, split_service.EMBEDDING_UNAVAILABLE,
    split_service.INVALID_ARGUMENT,
]))

PENDING = "claims are still being moved; the scheduled consolidation pass finishes it"


def _tool(backend: MagicMock) -> ReviewSplitTool:
    tool = ReviewSplitTool()
    tool.get_backend = MagicMock(return_value=backend)
    return tool


def _backend(**result) -> MagicMock:
    backend = MagicMock()
    backend.decide_split_suggestion = AsyncMock(
        return_value=result or {"status": "not_found"}
    )
    backend.request_entity_split = AsyncMock(return_value={"status": "preview"})
    backend.request_entity_split_undo = AsyncMock(return_value={"status": "preview"})
    return backend


def _preview_result() -> dict:
    both = [f"fact-both-{index:02d}" for index in range(12)]
    return {
        "status": "preview",
        "original_uuid": "orig-1",
        "counts": {
            "episodes": 2,
            "moved_facts": 3,
            "facts_citing_both": 12,
            "facts_without_source": 2,
            "assertions_moving": 4,
            "assertions_citing_both": 1,
            "assertions_without_source": 1,
            "left_in_place": {},
            "mentions_moved": 5,
        },
        "episode_uuids": ["ep-1", "ep-2"],
        "moved_fact_uuids": ["f-1", "f-2", "f-3"],
        "facts_citing_both": both,
        "facts_without_source": ["fact-nosrc-1", "fact-nosrc-2"],
        "moved_source_keys": ["a-1", "a-2", "a-3", "a-4"],
        "assertions_citing_both": ["assert-both-1"],
        "assertions_without_source": ["assert-nosrc-1"],
        "left_in_place": {},
        "mentions_moved": 5,
    }


def _split_result(scalar_state: str | None = "complete") -> dict:
    result = {
        "status": "split",
        "op_id": "op-9",
        "original_uuid": "orig-1",
        "new_uuid": "new-1",
        "counts": {
            "mentions_moved": 4,
            "facts_moved": 3,
            "assertions_moving": 2,
            "retention_copied": 1,
        },
    }
    if scalar_state is not None:
        result["scalar_state"] = scalar_state
    return result


def _undo_preview_result() -> dict:
    return {
        "status": "preview",
        "split_op_id": "op-9",
        "original_uuid": "orig-1",
        "new_uuid": "new-1",
        "episode_uuids": ["ep-1"],
        "moved_fact_uuids": ["f-1"],
        "rebound_source_keys": ["a-1"],
        "counts": {
            "mentions_moved": 2,
            "facts_moved": 1,
            "retention_removed": 1,
            "assertion_links_removed": 3,
        },
    }


def _undone_result(scalar_state: str | None = "complete") -> dict:
    result = {
        "status": "undone",
        "op_id": "undo-2",
        "split_op_id": "op-9",
        "original_uuid": "orig-1",
        "new_uuid": "new-1",
        "counts": {
            "mentions_moved": 4,
            "facts_moved": 3,
            "retention_removed": 2,
            "assertion_links_removed": 5,
        },
    }
    if scalar_state is not None:
        result["scalar_state"] = scalar_state
    return result


def test_metadata_declares_operator_namespaced_destructive() -> None:
    assert ReviewSplitTool.name == "review_split"
    assert ReviewSplitTool.title == "Review Split"
    assert ReviewSplitTool.required_tier == "operator"
    assert ReviewSplitTool.oauth_scopes == ("menhir:admin",)
    assert ReviewSplitTool.scope == ToolScope.NAMESPACED
    assert ReviewSplitTool.destructive_hint is True
    assert ReviewSplitTool.read_only_hint is False
    assert ReviewSplitTool.open_world_hint is False
    assert_tool_scopes_declared([ReviewSplitTool])
    validate_tool_metadata([ReviewSplitTool])


def test_description_names_every_decision_and_preview_default() -> None:
    for word in ("same_person", "clear", "split", "undo", "execute=true"):
        assert word in ReviewSplitTool.description
    assert "cannot split" not in ReviewSplitTool.description


def test_signature_and_registered_schema_expose_the_new_arguments() -> None:
    expected = [
        "entity_uuid", "conflict_key", "decision", "namespace",
        "episode_uuids", "new_name", "op_id", "execute",
    ]
    params = inspect.signature(ReviewSplitTool.endpoint).parameters
    assert list(params)[1:] == expected
    assert params["entity_uuid"].default == ""
    assert params["conflict_key"].default == ""
    assert params["decision"].default == ""
    assert params["namespace"].default == ""
    assert params["episode_uuids"].default is None
    assert params["new_name"].default == ""
    assert params["op_id"].default == ""
    assert params["execute"].default is False
    module_params = inspect.signature(review_split).parameters
    assert list(module_params) == expected
    assert module_params["episode_uuids"].default is None
    assert module_params["execute"].default is False


@pytest.mark.asyncio
async def test_registered_schema_exposes_the_new_arguments() -> None:
    from fastmcp import Client, FastMCP

    mcp = FastMCP("review-split-schema")
    ReviewSplitTool().register(mcp)
    async with Client(mcp) as client:
        tools = await client.list_tools()
    properties = set(tools[0].inputSchema.get("properties", {}))
    assert {
        "entity_uuid", "conflict_key", "decision", "namespace",
        "episode_uuids", "new_name", "op_id", "execute",
    } <= properties
    assert tools[0].annotations.destructiveHint is True


@pytest.mark.asyncio
async def test_invalid_decision_is_refused_before_any_backend_call() -> None:
    backend = _backend()
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="merge"
    )
    error_of(result, code="invalid_argument")
    assert "Invalid decision 'merge'" in text_of(result)
    backend.decide_split_suggestion.assert_not_called()
    backend.request_entity_split.assert_not_called()
    backend.request_entity_split_undo.assert_not_called()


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
@pytest.mark.parametrize(
    ("kwargs", "name"),
    [
        ({"entity_uuid": "", "episode_uuids": ["ep-1"], "new_name": "Nova Quill"},
         "entity_uuid"),
        ({"entity_uuid": "orig-1", "episode_uuids": [], "new_name": "Nova Quill"},
         "episode_uuids"),
        ({"entity_uuid": "orig-1", "episode_uuids": None, "new_name": "Nova Quill"},
         "episode_uuids"),
        ({"entity_uuid": "orig-1", "episode_uuids": ["ep-1"], "new_name": "  "},
         "new_name"),
    ],
)
async def test_split_requires_entity_episodes_and_name(kwargs, name) -> None:
    backend = _backend()
    result = await _tool(backend).execute(decision="split", **kwargs)
    error_of(result, code="invalid_argument")
    message = text_of(result)
    assert name in message
    assert "Nova Quill" not in message
    backend.request_entity_split.assert_not_called()


@pytest.mark.asyncio
async def test_undo_requires_op_id_or_entity_uuid() -> None:
    backend = _backend()
    result = await _tool(backend).execute(decision="undo")
    error_of(result, code="invalid_argument")
    assert "op_id or entity_uuid is required" in text_of(result)
    backend.request_entity_split_undo.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["same_person", "clear"])
@pytest.mark.parametrize(
    ("foreign", "name"),
    [
        ({"episode_uuids": ["ep-1"]}, "episode_uuids"),
        ({"new_name": "Nova Quill"}, "new_name"),
        ({"op_id": "op-1"}, "op_id"),
        ({"execute": True}, "execute"),
    ],
)
async def test_suggestion_decisions_refuse_foreign_arguments_by_name(
    decision, foreign, name
) -> None:
    backend = _backend(status="recorded", entity_uuid="e", conflict_key="k")
    result = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision=decision, **foreign
    )
    error_of(result, code="invalid_argument")
    message = text_of(result)
    assert name in message
    assert "Nova Quill" not in message
    backend.decide_split_suggestion.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("foreign", "name"),
    [
        ({"conflict_key": "k"}, "conflict_key"),
        ({"op_id": "op-1"}, "op_id"),
    ],
)
async def test_split_refuses_foreign_arguments_by_name(foreign, name) -> None:
    backend = _backend()
    result = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill", **foreign,
    )
    error_of(result, code="invalid_argument")
    message = text_of(result)
    assert name in message
    assert "Nova Quill" not in message
    backend.request_entity_split.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("foreign", "name"),
    [
        ({"conflict_key": "k"}, "conflict_key"),
        ({"episode_uuids": ["ep-1"]}, "episode_uuids"),
        ({"new_name": "Nova Quill"}, "new_name"),
    ],
)
async def test_undo_refuses_foreign_arguments_by_name(foreign, name) -> None:
    backend = _backend()
    result = await _tool(backend).execute(decision="undo", op_id="op-1", **foreign)
    error_of(result, code="invalid_argument")
    message = text_of(result)
    assert name in message
    assert "Nova Quill" not in message
    backend.request_entity_split_undo.assert_not_called()
@pytest.mark.asyncio
async def test_execute_false_is_not_a_given_argument_for_same_person() -> None:
    backend = _backend(status="recorded", entity_uuid="e", conflict_key="k")
    out = await _tool(backend).execute(
        entity_uuid="e", conflict_key="k", decision="same_person", execute=False
    )
    assert "Recorded that e is one person for k" in out
    assert backend.decide_split_suggestion.await_args.kwargs == {"decision": "same_person"}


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


# ---------------------------------------------------------------------------
# Split and undo: defaults, backend calls, reports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_split_default_is_preview_and_passes_a_real_bool_execute() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_preview_result())
    out = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1", "ep-2"],
        new_name="Nova Quill",
    )
    assert out.startswith("Preview only; nothing was changed.")
    call = backend.request_entity_split.await_args
    assert call.args == ("orig-1",)
    assert call.kwargs == {
        "episode_uuids": ["ep-1", "ep-2"],
        "new_name": "Nova Quill",
        "execute": False,
    }


@pytest.mark.asyncio
async def test_undo_default_is_preview_and_passes_a_real_bool_execute() -> None:
    backend = _backend()
    backend.request_entity_split_undo = AsyncMock(return_value=_undo_preview_result())
    out = await _tool(backend).execute(decision="undo", op_id="op-9")
    assert out.startswith("Preview only; nothing was changed.")
    call = backend.request_entity_split_undo.await_args
    assert call.args == ("op-9",)
    assert call.kwargs == {"execute": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", [1, 0, "true", "false", None])
async def test_non_bool_execute_never_executes_split_or_undo(execute) -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_preview_result())
    backend.request_entity_split_undo = AsyncMock(return_value=_undo_preview_result())
    await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill", execute=execute,
    )
    await _tool(backend).execute(decision="undo", op_id="op-9", execute=execute)
    assert backend.request_entity_split.await_args.kwargs["execute"] is False
    assert backend.request_entity_split_undo.await_args.kwargs["execute"] is False


@pytest.mark.asyncio
async def test_execute_true_is_passed_as_true_to_both_ops() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_split_result())
    backend.request_entity_split_undo = AsyncMock(return_value=_undone_result())
    await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill", execute=True,
    )
    await _tool(backend).execute(decision="undo", op_id="op-9", execute=True)
    assert backend.request_entity_split.await_args.kwargs["execute"] is True
    assert backend.request_entity_split_undo.await_args.kwargs["execute"] is True


@pytest.mark.asyncio
async def test_split_and_undo_pass_namespace_only_when_set() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_preview_result())
    backend.request_entity_split_undo = AsyncMock(return_value=_undo_preview_result())
    await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill",
    )
    await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill", namespace="tenant-a",
    )
    await _tool(backend).execute(decision="undo", op_id="op-9")
    await _tool(backend).execute(
        decision="undo", op_id="op-9", namespace="tenant-b", entity_uuid="orig-1"
    )
    split_calls = backend.request_entity_split.await_args_list
    assert "namespace" not in split_calls[0].kwargs
    assert split_calls[1].kwargs["namespace"] == "tenant-a"
    undo_calls = backend.request_entity_split_undo.await_args_list
    assert undo_calls[0].kwargs == {"execute": False}
    assert undo_calls[1].kwargs == {
        "execute": False, "entity_uuid": "orig-1", "namespace": "tenant-b",
    }


@pytest.mark.asyncio
async def test_preview_reports_counts_stays_capped_uuids_and_how_to_execute() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_preview_result())
    out = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1", "ep-2"],
        new_name="Nova Quill",
    )
    assert out.startswith("Preview only; nothing was changed.")
    assert "5 mentions" in out and "3 facts" in out and "4 claims" in out
    assert "Facts that STAY on the original because they cite both sides: 12 (" in out
    assert "fact-both-09" in out
    assert "fact-both-10" not in out and "fact-both-11" not in out
    assert "(+2 more)" in out
    assert "Facts that STAY on the original because they have no source: 2 (" in out
    assert "fact-nosrc-2" in out
    assert "Claims that STAY on the original because they cite both sides: 1 " in out
    assert "assert-both-1" in out
    assert "Claims that STAY on the original because they have no source: 1 " in out
    assert "assert-nosrc-1" in out
    assert "execute=true" in out and "review_split" in out
    assert "Nova Quill" not in out


@pytest.mark.asyncio
async def test_undo_preview_reports_counts_and_how_to_execute() -> None:
    backend = _backend()
    backend.request_entity_split_undo = AsyncMock(return_value=_undo_preview_result())
    out = await _tool(backend).execute(decision="undo", op_id="op-9")
    assert out.startswith("Preview only; nothing was changed.")
    assert "2 mentions" in out and "1 facts" in out
    assert "3 claims" in out and "1 retention" in out
    assert "op-9" in out and "execute=true" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scalar_state", "warns"),
    [("complete", False), ("not_needed", False), (None, False), ("pending", True)],
)
async def test_executed_split_report_and_pending_warning(scalar_state, warns) -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_split_result(scalar_state))
    out = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill", execute=True,
    )
    for piece in ("orig-1", "new-1", "op-9", "4 mentions", "3 facts", "2 claims"):
        assert piece in out
    assert "1 retention" in out
    assert "undo with decision=undo op_id=op-9" in out
    assert "The original's summary was NOT rewritten and may still describe both people." in out
    assert "will not be merged automatically again" in out
    assert (PENDING in out) is warns
    assert "Nova Quill" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scalar_state", "warns"),
    [("complete", False), ("not_needed", False), (None, False), ("pending", True)],
)
async def test_undone_report_counts_and_pending_warning(scalar_state, warns) -> None:
    backend = _backend()
    backend.request_entity_split_undo = AsyncMock(return_value=_undone_result(scalar_state))
    out = await _tool(backend).execute(decision="undo", op_id="op-9", execute=True)
    assert "op-9" in out and "undo-2" in out
    assert "4 mentions" in out and "3 facts" in out
    assert "5 claims" in out and "2 retention" in out
    assert (PENDING in out) is warns


# ---------------------------------------------------------------------------
# Refusals: one plain sentence per code, safe details, never the new name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", COORDINATOR_CODES)
async def test_every_coordinator_refusal_code_is_carried(code) -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(
        return_value={"status": "refused", "reason": code, "details": {}}
    )
    result = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill",
    )
    error_of(result, code=code)
    message = text_of(result).strip()
    assert message and message.endswith(".")
    assert message.count(".") == 1
    assert "Nova Quill" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        es.UNDO_BLOCKED, es.CHANGED, split_coordinator.ALREADY_UNDONE,
        split_coordinator.NOT_COMMITTED, split_service.OP_ID_REQUIRED,
    ],
)
async def test_undo_refusal_codes_are_carried(code) -> None:
    backend = _backend()
    backend.request_entity_split_undo = AsyncMock(
        return_value={"status": "refused", "reason": code, "details": {}}
    )
    result = await _tool(backend).execute(decision="undo", op_id="op-9", execute=True)
    error_of(result, code=code)
    assert text_of(result).strip().endswith(".")


@pytest.mark.asyncio
async def test_unknown_refusal_code_is_still_carried() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(
        return_value={"status": "refused", "reason": "future_code", "details": {}}
    )
    result = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill",
    )
    error_of(result, code="future_code")
    assert "future_code" in text_of(result)


@pytest.mark.asyncio
async def test_op_id_required_lists_standing_splits_without_the_new_name() -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value={
        "status": "refused",
        "reason": "op_id_required",
        "details": {
            "splits": [
                {"op_id": "op-a", "new_uuid": "new-a", "state": "COMMITTED"},
                {"op_id": "op-b", "new_uuid": "new-b", "state": "PREPARED"},
            ],
        },
    })
    result = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill",
    )
    error_of(result, code="op_id_required")
    message = text_of(result)
    assert "op-a" in message and "new-a" in message and "COMMITTED" in message
    assert "op-b" in message and "PREPARED" in message
    assert "Nova Quill" not in message


@pytest.mark.asyncio
async def test_undo_without_op_id_lists_entity_splits_through_op_id_required() -> None:
    backend = _backend()
    backend.request_entity_split_undo = AsyncMock(return_value={
        "status": "refused",
        "reason": "op_id_required",
        "details": {
            "splits": [
                {"op_id": "op-a", "new_uuid": "new-a", "state": "COMMITTED"},
            ],
        },
    })
    result = await _tool(backend).execute(decision="undo", entity_uuid="orig-1")
    error_of(result, code="op_id_required")
    call = backend.request_entity_split_undo.await_args
    assert call.args == ("",)
    assert call.kwargs == {"entity_uuid": "orig-1", "execute": False}
    message = text_of(result)
    assert "op-a" in message and "new-a" in message and "COMMITTED" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        {"message": "Nova Quill stored text", "error": "Nova Quill", "name": "Nova Quill"},
        {"reason": "Nova Quill", "uuid": "Nova Quill", "episode_uuids": ["Nova Quill"]},
        {"blockers": [{"reason": "Nova Quill", "uuids": ["Nova Quill"]}]},
    ],
)
async def test_new_name_never_appears_in_a_refusal(details) -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value={
        "status": "refused", "reason": "undo_blocked", "details": details,
    })
    result = await _tool(backend).execute(
        entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
        new_name="Nova Quill",
    )
    error_of(result, code="undo_blocked")
    assert "Nova Quill" not in text_of(result)


@pytest.mark.asyncio
async def test_refusal_details_carry_only_uuids_codes_and_counts(caplog) -> None:
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value={
        "status": "refused",
        "reason": "undo_blocked",
        "details": {
            "uuid": "orig-1",
            "count": 2,
            "blockers": [{"reason": "new_mention", "uuids": ["ep-9"]}],
            "message": "Nova Quill stored text",
            "error": "Nova Quill",
        },
    })
    with caplog.at_level(logging.DEBUG):
        result = await _tool(backend).execute(
            entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
            new_name="Nova Quill", execute=True,
        )
    error_of(result, code="undo_blocked")
    message = text_of(result)
    assert "orig-1" in message and "count=2" in message and "ep-9" in message
    assert "stored text" not in message
    assert "Nova Quill" not in message and "Nova Quill" not in caplog.text


# ---------------------------------------------------------------------------
# The pin is forced onto both backend ops
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pinned_caller_pins_namespace_onto_split_and_undo(monkeypatch) -> None:
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: "tenant-a")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: "tenant-a")
    backend = _backend()
    backend.request_entity_split = AsyncMock(return_value=_preview_result())
    backend.request_entity_split_undo = AsyncMock(return_value=_undo_preview_result())
    monkeypatch.setattr(ReviewSplitTool, "get_backend", lambda self: backend)
    token = bind_request_tier("operator")
    try:
        await ReviewSplitTool().execute(
            entity_uuid="orig-1", decision="split", episode_uuids=["ep-1"],
            new_name="Nova Quill", namespace="tenant-b",
        )
        await ReviewSplitTool().execute(
            decision="undo", op_id="op-9", namespace="tenant-b"
        )
    finally:
        reset_request_tier(token)
    assert backend.request_entity_split.await_args.kwargs["namespace"] == "tenant-a"
    assert backend.request_entity_split_undo.await_args.kwargs["namespace"] == "tenant-a"


class _PinSplitBackend:
    """Signatures match RuntimeProvider's, which the dispatch inspects."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def request_entity_split(
        self, entity_uuid, *, episode_uuids, new_name, namespace=None, execute=False
    ):
        self.calls.append((
            "request_entity_split",
            {"entity_uuid": entity_uuid, "episode_uuids": episode_uuids,
             "new_name": new_name, "namespace": namespace, "execute": execute},
        ))
        return {"status": "preview"}

    async def request_entity_split_undo(
        self, split_op_id, *, entity_uuid=None, namespace=None, execute=False
    ):
        self.calls.append((
            "request_entity_split_undo",
            {"split_op_id": split_op_id, "entity_uuid": entity_uuid,
             "namespace": namespace, "execute": execute},
        ))
        return {"status": "preview"}


class _Session:
    session_id = "sess-split-tool"


def _dispatch_pin(backend, op: str, body: dict):
    from menhir.api.routes_handlers import backend_invoke_impl

    return backend_invoke_impl(
        object(),
        op,
        body,
        backend_methods={op},
        required_tier_for_operation=lambda _op: "operator",
        require_tier=lambda _tier: None,
        try_record_destructive_op_rest=lambda _op: None,
        resolve_caller_session=lambda _req: _Session(),
        get_backend=lambda _req: backend,
        drain_background_errors=lambda _sid: [],
        logger=logging.getLogger("menhir.test.review_split"),
    )


@pytest.mark.unit
def test_pin_fake_matches_the_real_split_op_signatures() -> None:
    from menhir.core.backend_impl import RuntimeProvider

    for op in ("request_entity_split", "request_entity_split_undo"):
        assert (
            list(inspect.signature(getattr(RuntimeProvider, op)).parameters)
            == list(inspect.signature(getattr(_PinSplitBackend, op)).parameters)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("request_entity_split", {
            "entity_uuid": "orig-1", "episode_uuids": ["ep-1"], "new_name": "Nova",
            "execute": False, "namespace": "tenant-b",
        }),
        ("request_entity_split", {
            "entity_uuid": "orig-1", "episode_uuids": ["ep-1"], "new_name": "Nova",
            "execute": False,
        }),
        ("request_entity_split_undo", {
            "split_op_id": "op-9", "namespace": "tenant-b", "execute": False,
        }),
        ("request_entity_split_undo", {"split_op_id": "op-9", "execute": False}),
    ],
)
async def test_dispatch_forces_the_pinned_silo_onto_both_split_ops(monkeypatch, op, body) -> None:
    from menhir.api import routes_handlers

    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "tenant-a")
    backend = _PinSplitBackend()
    await _dispatch_pin(backend, op, body)
    assert backend.calls[0][1]["namespace"] == "tenant-a"
