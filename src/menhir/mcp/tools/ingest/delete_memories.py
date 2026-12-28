"""MCP tool: delete_memories -- erase up to 100 ids, each exactly as delete_memory does (#476)."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any

from menhir.core.request_context import get_call_time_limit
from menhir.domain.erasure import own_erase_id
from menhir.mcp.contracts import ToolScope
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseJsonTool
from menhir.mcp.tools.ingest.delete_memory import OUTSIDE_NAMESPACE, describe_erase

MAX_IDS = 100
#: Stop starting new erases after this long, so the caller gets a per-id report (with the rest
#: marked not_run) instead of the 120 s tool timeout cutting the call off mid-batch.
TIME_BUDGET_SECONDS = 90.0
#: The tool timeout when none is bound to the call, and the part of it kept for the report.
DEFAULT_CALL_LIMIT_SECONDS = 120.0
REPORT_MARGIN_SECONDS = 10.0
NOT_RUN = "not_run"
OUTCOME_UNKNOWN = "outcome_unknown"
ERROR = "error"
WOULD_ERASE = "would_erase"


def _erase_result(
    target: str, outcome: dict[str, Any], **extra: object
) -> dict[str, Any]:
    """One result row, naming this erase's own op id only when the outcome has one."""
    op_id = own_erase_id(outcome)
    return {
        "id": target,
        "reason": outcome.get("reason"),
        "message": describe_erase(target, outcome, include_id=False),
        **({"op_id": op_id} if op_id is not None else {}),
        **extra,
    }


async def delete_memories(
    node_uuids: list[str], namespace: str = "", dry_run: bool = True
) -> str:
    """Erase up to 100 memories by id, each exactly as delete_memory erases one.

    Accepts the same ids as delete_memory (memory, entity, TurnEvidence turn and typed-assertion
    ids); list_namespace_memories returns them. Previews by default: pass dry_run=false to erase.

    Args:
        node_uuids: 1-100 canonical uuids. Any invalid id refuses the whole call; nothing runs.
        namespace: Restrict to one silo; an id proven to be in another silo is refused. A pinned
            client has this forced.
        dry_run: Report what each id resolves to without erasing (default true).

    Returns:
        JSON with one result per distinct id (reason + message) and totals by reason.
    """

    return await DeleteMemoriesTool().execute(
        node_uuids=node_uuids, namespace=namespace, dry_run=dry_run
    )


class DeleteMemoriesTool(BaseJsonTool):
    name = "delete_memories"
    scope = ToolScope.NAMESPACED
    required_tier = "operator"
    title = "Delete Memories"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = True
    open_world_hint = False
    description = (
        "Erase up to 100 memories by id, each as delete_memory does. Previews unless dry_run=false."
    )

    async def endpoint(
        self, node_uuids: list[str], namespace: str = "", dry_run: bool = True
    ) -> str:
        from menhir.domain.erase_target import normalize_erase_target

        raw = list(node_uuids or [])
        if not raw:
            raise McpToolRefusal("no ids given; nothing was erased")
        if len(raw) > MAX_IDS:
            raise McpToolRefusal(
                f"{len(raw)} ids exceeds the limit of {MAX_IDS} per call; nothing was erased",
                hint=f"Send at most {MAX_IDS} ids per call.",
            )
        invalid = [repr(v) for v in raw if normalize_erase_target(v) is None]
        if invalid:
            raise McpToolRefusal(
                "invalid ids (expected the full 36-character uuid form); nothing was erased: "
                + ", ".join(invalid)
            )
        targets: list[str] = []
        for value in raw:
            target = normalize_erase_target(value)
            if target not in targets:
                targets.append(target)

        backend = self.get_backend()
        ns = namespace.strip() or None
        started = time.monotonic()
        call_limit = get_call_time_limit() or DEFAULT_CALL_LIMIT_SECONDS
        # One stalled erase must not cost the report on the others (#1810).
        last_wait = started + call_limit - REPORT_MARGIN_SECONDS
        deadline = min(started + TIME_BUDGET_SECONDS, last_wait)
        erase_sent: set[str] = set()

        async def run_one(target: str) -> dict[str, Any]:
            # Ownership guard, per id, exactly as delete_memory: refuse only an id proven to
            # be in another silo; absent-from-graph proceeds (graph_already_absent).
            in_namespace = None
            if ns is not None:
                in_namespace = await backend.fetch_memory_by_uuid(target, namespace=ns)
                if in_namespace is None and await backend.fetch_memory_by_uuid(target) is not None:
                    return _erase_result(target, {"reason": OUTSIDE_NAMESPACE, "namespace": ns})
            if dry_run:
                node = in_namespace or await backend.fetch_memory_by_uuid(target)
                return self._preview(target, node)
            erase_sent.add(target)
            outcome = dict(await backend.erase_memory(target, namespace=ns) or {})
            codes = outcome.get("incomplete_reasons")
            return _erase_result(
                target, outcome, **({"incomplete_reasons": list(codes)} if codes else {})
            )

        results: list[dict[str, Any]] = []
        for index, target in enumerate(targets):
            now = time.monotonic()
            if now > deadline:
                results.extend(
                    {
                        "id": rest,
                        "reason": NOT_RUN,
                        "message": "Not attempted: this call's time budget ran out. Nothing was "
                        "erased for this id; re-run with the remaining ids.",
                    }
                    for rest in targets[index:]
                )
                break
            try:
                results.append(await asyncio.wait_for(run_one(target), last_wait - now))
            except Exception as exc:  # one id's failure must not hide the others' results
                results.append(self._failure(target, exc, erase_sent=target in erase_sent))

        return self.render_json({
            "dry_run": dry_run,
            "namespace": ns,
            "requested": len(raw),
            "distinct": len(targets),
            "totals": dict(Counter(str(r["reason"]) for r in results)),
            "results": results,
        })

    @staticmethod
    def _failure(target: str, exc: Exception, *, erase_sent: bool) -> dict[str, Any]:
        timed_out = isinstance(exc, asyncio.TimeoutError)
        what = "timed out" if timed_out else f"raised {type(exc).__name__}: {exc}"
        if not erase_sent:
            message = f"Looking up {target} {what}. Nothing was erased for this id; retry it."
        elif timed_out:
            message = (
                f"No answer for {target} in time. Its erase may have completed or "
                "may still be running; run delete_memories again for this id to find out."
            )
            return {"id": target, "reason": OUTCOME_UNKNOWN, "message": message}
        else:
            message = f"Erasure of {target} {what}. It may not have completed; retry this id."
        return {"id": target, "reason": ERROR, "message": message}

    @staticmethod
    def _preview(target: str, node: dict[str, Any] | None) -> dict[str, Any]:
        if node is None:
            return {
                "id": target,
                "reason": WOULD_ERASE,
                "found_as": "not_a_memory_node",
                "message": f"{target} is not a memory or entity node: it may be a TurnEvidence "
                "turn or typed-assertion id, or absent. A real run attempts the erase and "
                "reports what it found.",
            }
        return {
            "id": target,
            "reason": WOULD_ERASE,
            "found_as": "memory",
            "namespace": node.get("namespace"),
            "message": f"Would erase memory {target} (namespace {node.get('namespace')!r}).",
        }
