"""#476: delete_memories erases a capped batch exactly as delete_memory erases one id.

Drives the tool endpoints with a fake backend, so only the batch contract is under test: the cap,
up-front validation, the default preview, the per-id ownership guard, keep-going on failure and
the time budget. The real erase is exercised in test_delete_memories_online.py.
"""

from __future__ import annotations

import ast
import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.mcp.error_contract import error_of, text_of
from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
from menhir.mcp.tools.ingest import delete_memories as batch_module
from menhir.mcp.tools.ingest.delete_memories import MAX_IDS, DeleteMemoriesTool
from menhir.mcp.tools.ingest.delete_memory import (
    OUTSIDE_NAMESPACE,
    DeleteMemoryTool,
    describe_erase,
)
from menhir.mcp.tools.ops.list_namespace_memories import ListNamespaceMemoriesTool
from menhir.services.erasure_resend import unfinished_reply

pytestmark = [pytest.mark.unit]

_SRC = Path(__file__).resolve().parents[1] / "src" / "menhir"


def _ids(n: int) -> list[str]:
    return [str(uuid.UUID(int=i + 1)) for i in range(n)]


class _Backend:
    """Records every erase. ``owners`` maps an id to the namespace it lives in (absent = gone)."""

    def __init__(self, owners: dict[str, str] | None = None,
                 outcomes: dict[str, Any] | None = None) -> None:
        self.owners = owners or {}
        self.outcomes = outcomes or {}
        self.erased: list[tuple[str, str | None]] = []

    async def fetch_memory_by_uuid(self, node_uuid: str, namespace: str | None = None):
        owner = self.owners.get(node_uuid)
        if owner is None or (namespace is not None and owner != namespace):
            return None
        return {"uuid": node_uuid, "namespace": owner}

    async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict:
        self.erased.append((node_uuid, namespace))
        outcome = self.outcomes.get(node_uuid, {"reason": "erased", "purged": {}})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _call(monkeypatch, backend: _Backend, **kwargs: Any) -> dict:
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    return json.loads(asyncio.run(DeleteMemoriesTool().endpoint(**kwargs)))


def _refused(monkeypatch, backend: _Backend, **kwargs: Any) -> dict:
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    result = asyncio.run(DeleteMemoriesTool().execute(**kwargs))
    return error_of(result, code="invalid_argument", tool="delete_memories")


def test_a_row_carries_the_reason_codes_only_when_there_are_any(monkeypatch) -> None:
    ids = _ids(2)
    codes = ["observation_drop_failed"]
    backend = _Backend(
        outcomes={ids[0]: {"reason": "erased_incomplete", "incomplete_reasons": codes}}
    )
    rows = _call(monkeypatch, backend, node_uuids=ids, dry_run=False)["results"]
    assert rows[0]["incomplete_reasons"] == codes
    assert "incomplete_reasons" not in rows[1]


def test_over_the_cap_is_refused_with_nothing_run(monkeypatch) -> None:
    """Fails if a 101-id call erases anything or is silently truncated to 100."""
    backend = _Backend()
    result = _refused(monkeypatch, backend, node_uuids=_ids(MAX_IDS + 1), dry_run=False)
    assert "exceeds the limit of 100" in result["message"]
    assert backend.erased == []


def test_exactly_the_cap_runs(monkeypatch) -> None:
    backend = _Backend()
    result = _call(monkeypatch, backend, node_uuids=_ids(MAX_IDS), dry_run=False)
    assert len(backend.erased) == MAX_IDS
    assert result["totals"] == {"erased": MAX_IDS}


def test_one_invalid_id_refuses_the_whole_call(monkeypatch) -> None:
    """Fails if the valid ids run when another id in the same call is a short/partial id."""
    backend = _Backend()
    result = _refused(monkeypatch, backend, node_uuids=[*_ids(2), "e"], dry_run=False)
    assert "'e'" in result["message"]
    assert backend.erased == []


def test_empty_list_is_refused(monkeypatch) -> None:
    backend = _Backend()
    assert "no ids" in _refused(monkeypatch, backend, node_uuids=[], dry_run=False)["message"]


def test_default_is_a_preview_that_erases_nothing(monkeypatch) -> None:
    """Fails if omitting dry_run erases (the default must be the preview)."""
    ids = _ids(2)
    backend = _Backend(owners={ids[0]: "default"})
    result = _call(monkeypatch, backend, node_uuids=ids)
    assert result["dry_run"] is True
    assert backend.erased == []
    found = {r["id"]: r["found_as"] for r in result["results"]}
    assert found == {ids[0]: "memory", ids[1]: "not_a_memory_node"}


def test_duplicates_and_case_are_collapsed(monkeypatch) -> None:
    one = _ids(1)[0]
    backend = _Backend()
    result = _call(monkeypatch, backend, node_uuids=[one, one.upper(), f" {one} "], dry_run=False)
    assert backend.erased == [(one, None)]
    assert result["requested"] == 3 and result["distinct"] == 1


def test_an_id_in_another_namespace_is_refused_and_the_rest_run(monkeypatch) -> None:
    """Fails if the batch erases an id proven to belong to another silo (the delete_memory guard)."""
    mine, theirs, gone = _ids(3)
    backend = _Backend(owners={mine: "default", theirs: "other"})
    result = _call(monkeypatch, backend, node_uuids=[mine, theirs, gone], namespace="default",
                   dry_run=False)
    assert backend.erased == [(mine, "default"), (gone, "default")]
    reasons = {r["id"]: r["reason"] for r in result["results"]}
    assert reasons[theirs] == "outside_namespace"
    # Absent from the graph still proceeds: graph_already_absent is a supported erase path.
    assert reasons[gone] == "erased"


def test_a_failing_id_does_not_stop_the_batch(monkeypatch) -> None:
    first, bad, last = _ids(3)
    backend = _Backend(outcomes={bad: PermissionError("pinned elsewhere")})
    result = _call(monkeypatch, backend, node_uuids=[first, bad, last], dry_run=False)
    assert [e[0] for e in backend.erased] == [first, bad, last]
    reasons = {r["id"]: r["reason"] for r in result["results"]}
    assert reasons == {first: "erased", bad: "error", last: "erased"}
    assert "may not have completed" in result["results"][1]["message"]


def test_messages_match_delete_memory(monkeypatch) -> None:
    """Fails if the batch words an outcome differently from delete_memory for the same outcome."""
    target = _ids(1)[0]
    outcome = {"reason": "erased_incomplete", "derived": {"unknown_provenance": 2}}
    backend = _Backend(outcomes={target: outcome})
    result = _call(monkeypatch, backend, node_uuids=[target], dry_run=False)
    assert result["results"][0]["message"] == describe_erase(target, outcome)


def test_time_budget_reports_the_rest_as_not_run(monkeypatch) -> None:
    """Fails if a batch past its budget keeps erasing or drops the unattempted ids silently."""
    ids = _ids(4)
    from types import SimpleNamespace

    # deadline = 0 + budget; ids 1-2 start inside it, id 3 finds it spent.
    clock = iter([0.0, 0.0, 1.0, 1000.0])
    monkeypatch.setattr(batch_module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    backend = _Backend()
    result = _call(monkeypatch, backend, node_uuids=ids, dry_run=False)
    assert [e[0] for e in backend.erased] == ids[:2]
    assert [r["reason"] for r in result["results"]] == ["erased", "erased", "not_run", "not_run"]


def test_a_stalled_erase_does_not_cost_the_report_on_the_others(monkeypatch) -> None:
    """#1810: the tool timeout used to end the call, so finished erases went unreported."""
    done, stuck, rest = _ids(3)

    class _Stalls(_Backend):
        async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict:
            if node_uuid == stuck:
                self.erased.append((node_uuid, namespace))
                await asyncio.sleep(30)
            return await super().erase_memory(node_uuid, namespace)

    monkeypatch.setattr(batch_module, "REPORT_MARGIN_SECONDS", 1.0, raising=False)
    monkeypatch.setattr(batch_module, "TIME_BUDGET_SECONDS", 0.5)
    monkeypatch.setattr(DeleteMemoriesTool, "timeout_for", lambda self, *a, **k: 2)
    backend = _Stalls()
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    text = text_of(asyncio.run(
        DeleteMemoriesTool().execute(node_uuids=[done, stuck, rest], dry_run=False)
    ))
    rows = json.loads(text)["results"]
    assert [r["reason"] for r in rows] == ["erased", "outcome_unknown", "not_run"]
    assert "may have completed" in rows[1]["message"]
    assert [e[0] for e in backend.erased] == [done, stuck]


@pytest.mark.parametrize("more", [{}, {"dry_run": False, "namespace": "mine"}])
def test_a_stalled_lookup_reports_every_id_and_does_not_claim_an_erase(monkeypatch, more) -> None:
    done, stuck, rest = _ids(3)

    class _Stalls(_Backend):
        async def fetch_memory_by_uuid(self, node_uuid: str, *args: Any, **kwargs: Any) -> dict | None:
            if node_uuid == stuck:
                await asyncio.sleep(30)
            return {"uuid": node_uuid}

    monkeypatch.setattr(batch_module, "REPORT_MARGIN_SECONDS", 1.0)
    monkeypatch.setattr(batch_module, "TIME_BUDGET_SECONDS", 0.5)
    monkeypatch.setattr(DeleteMemoriesTool, "timeout_for", lambda self, *a, **k: 2)
    backend = _Stalls()
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    text = text_of(asyncio.run(
        DeleteMemoriesTool().execute(node_uuids=[done, stuck, rest], **more)
    ))
    rows = json.loads(text)["results"]
    assert [r["reason"] for r in rows][1:] == ["error", "not_run"]
    assert "Nothing was erased" in rows[1]["message"]
    assert stuck not in [e[0] for e in backend.erased]


def test_batch_endpoint_carries_namespace_and_the_ownership_lookup() -> None:
    """The ET-002 census for delete_memories: the pin must reach it and it must look before erasing."""
    for fname, cls_name in (("delete_memories.py", "DeleteMemoriesTool"),
                            ("delete_memory.py", "DeleteMemoryTool")):
        tree = ast.parse((_SRC / "mcp/tools/ingest" / fname).read_text(encoding="utf-8"))
        cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls_name)
        endpoint = next(n for n in cls.body
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == "endpoint")
        assert "namespace" in [a.arg for a in endpoint.args.args]
        assert any(isinstance(c, ast.Call) and getattr(c.func, "attr", None)
                   == "fetch_memory_by_uuid" for c in ast.walk(endpoint))


def test_tiers_and_hosted_access() -> None:
    """Owner decisions: both operator tier; delete_memories is not hosted-denied like delete_namespace."""
    from menhir.access_contract import OPERATOR_DENIED_TOOLS

    assert DeleteMemoriesTool.required_tier == "operator"
    assert ListNamespaceMemoriesTool.required_tier == "operator"
    assert ListNamespaceMemoriesTool.read_only_hint is True
    assert DeleteMemoryTool.required_tier == "operator"
    assert "delete_memories" not in OPERATOR_DENIED_TOOLS
    assert "list_namespace_memories" not in OPERATOR_DENIED_TOOLS
    assert "delete_namespace" in OPERATOR_DENIED_TOOLS


def test_listing_op_is_operator_on_the_internal_dispatch() -> None:
    from menhir.api.routes_support import _BACKEND_METHODS, _OP_TIER_OPERATOR

    assert "list_namespace_records" in _BACKEND_METHODS
    assert "list_namespace_records" in _OP_TIER_OPERATOR


class _Graph:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def list_namespace_records(self, namespace, **kwargs):
        self.calls.append((namespace, kwargs))
        return [{"id": f"id-{i}"} for i in range(kwargs["limit"])]

    def delete_namespace(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("delete_namespace must not reach the graph for 'default'")


class _Runtime(RuntimeProviderDataOpsMixin):
    def __init__(self) -> None:
        self.built = type("B", (), {"graph_adapter": _Graph()})()

    async def _off_loop(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


@pytest.mark.parametrize("spelling", ["default", " default ", "", "   "])
def test_delete_namespace_refuses_every_default_spelling(spelling: str) -> None:
    """Fails if any spelling of the default silo (including ' default ') gets past the refusal."""
    runtime = _Runtime()
    with pytest.raises(ValueError, match="refusing to delete the default/shared namespace"):
        asyncio.run(runtime.delete_namespace(spelling, force=True))


def test_listing_clamps_the_page_and_forces_the_pin(monkeypatch) -> None:
    import menhir.core.backend_runtime_data_ops_records as ops

    runtime = _Runtime()
    page = asyncio.run(runtime.list_namespace_records("default", limit=500))
    assert len(page["items"]) == 100 and page["next_after_id"] == "id-99"
    monkeypatch.setattr(ops, "pinned_namespace", lambda: "tenant-a")
    asyncio.run(runtime.list_namespace_records("default", limit=5))
    assert runtime.built.graph_adapter.calls[-1][0] == "tenant-a"


def test_listing_tool_rejects_an_unknown_kind() -> None:
    result = asyncio.run(ListNamespaceMemoriesTool().execute(kind="entity"))
    error_of(result, code="invalid_argument")
    assert "unknown kind" in text_of(result)


def _single_reply(monkeypatch, outcome: dict[str, Any]) -> str:
    target = _ids(1)[0]
    backend = _Backend(outcomes={target: outcome})
    monkeypatch.setattr(DeleteMemoryTool, "get_backend", lambda self: backend)
    return text_of(asyncio.run(DeleteMemoryTool().execute(node_uuid=target)))


@pytest.mark.parametrize(
    "outcome",
    [
        {"reason": "erased", "op_id": "op-1"},
        {"reason": "nothing_to_erase", "op_id": "op-1"},
        {"reason": "erased_incomplete", "op_id": "op-1"},
        {"reason": "residual_content_after_purge", "op_id": "op-1"},
    ],
    ids=["erased", "nothing_to_erase", "erased_incomplete", "residual_content_after_purge"],
)
def test_delete_memory_reply_names_its_own_erase_id_once(monkeypatch, outcome) -> None:
    text = _single_reply(monkeypatch, outcome)
    assert text.count("Erase id: op-1.") == 1


@pytest.mark.parametrize(
    "outcome",
    [
        {"reason": "erased_incomplete", "incomplete_reasons": ["foreign_target"]},
        {"reason": "invalid_target"},
        {"reason": OUTSIDE_NAMESPACE, "namespace": "other"},
        {"reason": "erased"},
        {"reason": "nothing_to_erase", "op_id": ""},
    ],
    ids=["foreign_target", "invalid_target", "outside_namespace", "no_op_id", "empty_op_id"],
)
def test_delete_memory_reply_omits_erase_id_without_its_own(monkeypatch, outcome) -> None:
    text = _single_reply(monkeypatch, outcome)
    assert "Erase id:" not in text


def test_delete_memory_rejects_invalid_uuid_without_an_erase_id(monkeypatch) -> None:
    backend = _Backend()
    monkeypatch.setattr(DeleteMemoryTool, "get_backend", lambda self: backend)
    text = text_of(asyncio.run(DeleteMemoryTool().execute(node_uuid="e")))
    assert "Erase id:" not in text
    assert backend.erased == []


@pytest.mark.parametrize(
    "reason", ["namespace_erase_unfinished", "erase_in_progress", "erase_needs_operator"]
)
def test_delete_memory_reply_never_names_the_blocking_erases_id(monkeypatch, reason) -> None:
    text = _single_reply(monkeypatch, unfinished_reply(reason, "op-other"))
    assert "Erase id:" not in text


def test_batch_entries_carry_own_op_id_and_message_does_not_repeat_it(monkeypatch) -> None:
    with_id, no_id, blocking = _ids(3)
    backend = _Backend(
        outcomes={
            with_id: {"reason": "erased", "op_id": "op-1"},
            no_id: {"reason": "erased"},
            blocking: unfinished_reply("erase_in_progress", "op-other"),
        }
    )
    rows = {
        r["id"]: r
        for r in _call(monkeypatch, backend, node_uuids=[with_id, no_id, blocking],
                       dry_run=False)["results"]
    }
    assert rows[with_id]["op_id"] == "op-1"
    assert "Erase id:" not in rows[with_id]["message"]
    assert "op-1" not in rows[with_id]["message"]
    assert "op_id" not in rows[no_id]
    assert "op_id" not in rows[blocking]
    assert "Erase id:" not in rows[no_id]["message"]
    assert "Erase id:" not in rows[blocking]["message"]


def test_batch_id_in_another_namespace_carries_no_erase_id(monkeypatch) -> None:
    mine, theirs = _ids(2)
    backend = _Backend(
        owners={mine: "default", theirs: "other"},
        outcomes={mine: {"reason": "erased", "op_id": "op-1"}},
    )
    rows = {
        r["id"]: r
        for r in _call(monkeypatch, backend, node_uuids=[mine, theirs], namespace="default",
                       dry_run=False)["results"]
    }
    refused = rows[theirs]
    assert refused["reason"] == "outside_namespace"
    assert "op_id" not in refused
    assert "Erase id:" not in refused["message"]
    assert rows[mine]["op_id"] == "op-1"
    assert "Erase id:" not in rows[mine]["message"]
