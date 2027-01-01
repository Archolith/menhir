"""#1346, offline: the refusal's late-joiner check on Neo4j, its tool hint, and the review pass."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.infrastructure.consolidation_queries_core import ConflictResolveRefused
from menhir.infrastructure.fence_reasons import SEVERAL_NAMESPACES, several_namespaces_detail
from tests.test_conflict_resolve_tx import GROUP, _adapter, _Graph, _node
from tests._erasure_fence_fakes import NoErase

pytestmark = pytest.mark.unit


class _NamespacedGraph(_Graph):
    """The resolver tests' graph, answering with each node's own namespace."""

    def _answer(self, q: str, p: dict[str, Any]) -> list[dict[str, Any]]:
        keys = sorted({n.get("namespace") or "default" for n in self._group(p)})
        rows = super()._answer(q, p)
        for row in rows:
            if "fence_key" in row:
                row["fence_key"] = self.nodes[row["uuid"]].get("namespace") or "default"
            elif "AS fence_keys" in q:
                row["fence_keys"] = keys
        return rows


@pytest.mark.parametrize(
    ("action", "joins_after"),
    [
        ("keep_both", "_conflict_resolve_lock"),
        ("replace", "n.freshness = 'GONE'"),
        ("discard_new", "n.freshness = 'GONE'"),
    ],
)
def test_a_member_joining_before_the_last_write_rolls_the_resolve_back(
    action: str, joins_after: str
) -> None:
    graph = _NamespacedGraph([_node("keep", "kept"), _node("t1", "other")])
    before = graph.snapshot()
    graph.after(
        joins_after,
        lambda g: g.nodes.update(late=_node("late", "late text", namespace="ns-a")),
    )
    keep = {} if action == "keep_both" else {"keep_uuid": "keep"}

    with pytest.raises(ConflictResolveRefused) as refused:
        _adapter(graph).resolve_conflict_group(GROUP, action, **keep)

    assert refused.value.reason == SEVERAL_NAMESPACES
    assert {u: graph.nodes[u] for u in before} == before


def _refusal() -> ConflictResolveRefused:
    return ConflictResolveRefused(
        SEVERAL_NAMESPACES, several_namespaces_detail(["default", "ns-a"]) or ""
    )


async def test_the_tool_says_to_name_a_namespace() -> None:
    from menhir.mcp.telemetry.tracker import McpToolRefusal
    from menhir.mcp.tools.conflict.resolve_conflict import ResolveConflictTool

    backend = MagicMock()
    backend.list_conflict_groups = AsyncMock(return_value=[{
        "group_id": GROUP, "status": "unresolved",
        "members": [{"uuid": u, "name": u, "status": "unresolved"} for u in ("keep", "t1")],
    }])
    # A remote backend raises a plain ValueError with the same message.
    backend.resolve_conflict_group = AsyncMock(side_effect=ValueError(str(_refusal())))
    tool = ResolveConflictTool()
    tool.get_backend = MagicMock(return_value=backend)

    with pytest.raises(McpToolRefusal) as refused:
        await tool.endpoint(group_id=GROUP, action="keep_both")

    assert "default, ns-a" in str(refused.value)
    assert refused.value.code == "refused"
    assert "namespace set to one of them" in refused.value.hint
    assert "only keep_both" in refused.value.hint


@pytest.mark.parametrize("removed", [True, False])
async def test_the_background_review_takes_out_the_listed_member_and_goes_on(removed: bool) -> None:
    """The listing hides retired members, so a mixed group can look like a lone member."""
    from menhir.services.lifecycle_conflicts import LifecycleConflictMixin

    cleared: list[str] = []
    taken_out: list[tuple[str, str, dict[str, Any]]] = []

    def resolve(group_id: str, **_kw: Any) -> dict[str, Any]:
        if group_id == "mixed":
            raise _refusal()
        cleared.append(group_id)
        return {"resolved": 1}

    def remove(group_id: str, uuid: str, **kw: Any) -> dict[str, Any]:
        taken_out.append((group_id, uuid, kw))
        return {"removed": removed}

    class _Service(LifecycleConflictMixin):
        def __init__(self) -> None:
            self.graph_adapter = NoErase.on(SimpleNamespace(
                list_conflict_groups=lambda **_k: [
                    {"group_id": g, "members": [{"uuid": g, "name": g}]} for g in ("mixed", "solo")
                ],
                resolve_conflict_group=resolve,
                remove_conflict_member=remove,
            ))
            self.llm = object()
            self.graphiti_client = None

    result = await _Service().confirm_pending_conflicts(limit=5)

    assert cleared == ["solo"]
    [(group_id, uuid, options)] = taken_out
    assert (group_id, uuid) == ("mixed", "mixed")
    assert options["reviewed_uuids"] == []  # refused if a live member has joined
    assert (result["cleared"], result["errors"]) == ((2, 0) if removed else (1, 1))
