"""#1346: a conflict group in several namespaces is resolved only for a namespace the caller names.

Both engines, through the shared fixtures.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.consolidation_queries_core import ConflictResolveRefused
from menhir.infrastructure.falkor_backend.consolidation import FalkorConflictResolveRefused
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.lifecycle_conflicts import LifecycleConflictMixin
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_REFUSED = (ConflictResolveRefused, FalkorConflictResolveRefused)
_ACTIONS = ("keep_both", "replace", "discard_new")


@pytest.fixture
def group(store: Any) -> Iterator[SimpleNamespace]:
    tag = uuid4().hex[:8]
    made = SimpleNamespace(
        store=store, adapter=MemoryGraphAdapter(neo4j=store), gid=f"g-{tag}",
        other=f"ns-a-{tag}", uuids=[], tag=tag,
    )
    yield made
    store.execute("MATCH (n:Entity) WHERE n.uuid IN $us DETACH DELETE n", params={"us": made.uuids})
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) DETACH DELETE f",
        params={"k": made.other},
    )


def _member(group: SimpleNamespace, name: str, content: str, **props: Any) -> str:
    uuid = f"{name}-{group.tag}"
    group.uuids.append(uuid)
    group.store.execute(
        "CREATE (n:Entity {uuid: $uuid, name: $uuid, content: $content, scope: 'PERSISTENT', "
        "freshness: 'ACTIVE', conflict_group_id: $gid, conflict_status: 'unresolved'}) "
        "SET n += $props",
        params={"uuid": uuid, "content": content, "gid": group.gid, "props": props},
    )
    return uuid


def _snapshot(group: SimpleNamespace) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in group.store.execute(
            "MATCH (n:Entity) WHERE n.uuid IN $us RETURN n.uuid AS uuid, properties(n) AS props "
            "ORDER BY uuid",
            params={"us": group.uuids},
        )
    ]


def _erase_in_flight(group: SimpleNamespace) -> None:
    group.store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $k, erasure_epoch: 1, "
        "erasing_ops: ['op-1346']})",
        params={"k": group.other},
    )


def _resolve(group: SimpleNamespace, action: str, keep: str, **kw: Any) -> dict[str, Any]:
    if action != "keep_both":
        kw["keep_uuid"] = keep
    return group.adapter.resolve_conflict_group(group.gid, action, **kw)


@pytest.mark.parametrize("action", _ACTIONS)
def test_an_unscoped_resolve_of_a_mixed_group_is_refused(
    group: SimpleNamespace, action: str
) -> None:
    """The keep has no namespace, so only the ``default`` fence would be checked. The other
    member has no text to absorb, which is what let it be retired mid-erase."""
    keep = _member(group, "keep", "kept text")
    _member(group, "blank", "", namespace=group.other)
    _erase_in_flight(group)
    before = _snapshot(group)

    with pytest.raises(_REFUSED) as refused:
        _resolve(group, action, keep)

    assert refused.value.reason == "several_namespaces"
    assert "default" in str(refused.value) and group.other in str(refused.value)
    assert _snapshot(group) == before


def test_a_member_that_is_not_removed_counts(group: SimpleNamespace) -> None:
    keep = _member(group, "keep", "kept text")
    remove = _member(group, "remove", "removed text")
    _member(group, "bystander", "other text", group_id=group.other)
    before = _snapshot(group)

    with pytest.raises(_REFUSED) as refused:
        _resolve(group, "replace", keep, remove_uuid=remove)

    assert refused.value.reason == "several_namespaces"
    assert _snapshot(group) == before


@pytest.mark.parametrize("action", _ACTIONS)
def test_naming_a_namespace_resolves_only_its_members(group: SimpleNamespace, action: str) -> None:
    keep = _member(group, "keep", "kept text", namespace=group.other)
    second = _member(group, "second", "second text", namespace=group.other)
    outside = _member(group, "outside", "outside text")

    result = _resolve(group, action, keep, namespace=group.other)

    assert result["member_uuids"] == sorted([keep, second])
    rows = {row["uuid"]: row["props"] for row in _snapshot(group)}
    assert rows[keep]["conflict_status"] == rows[second]["conflict_status"] == "resolved"
    assert rows[outside]["conflict_status"] == "unresolved"
    assert rows[outside]["conflict_group_id"] == group.gid


@pytest.mark.parametrize("action", _ACTIONS)
def test_every_spelling_of_one_namespace_is_one_namespace(
    group: SimpleNamespace, action: str
) -> None:
    keep = _member(group, "keep", "kept text")
    _member(group, "blank", "second text", namespace="", group_id="")
    _member(group, "named", "third text", namespace="default")

    result = _resolve(group, action, keep)

    assert result["member_uuids"] == sorted(group.uuids)
    assert {row["props"]["conflict_status"] for row in _snapshot(group)} == {"resolved"}


def test_a_member_that_joins_after_the_locked_read_is_not_changed(
    group: SimpleNamespace, engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last write covers the whole group, so it must check the members it finds."""
    if engine == "neo4j":
        pytest.skip("needs a statement hook inside the transaction; the check is on the write's rows")
    keep = _member(group, "keep", "kept text")
    _member(group, "remove", "removed text")
    real, late = group.store.execute, []

    def execute(cypher: str, *args: Any, **kwargs: Any) -> Any:
        if "UNWIND $bridge_sources" in cypher and not late:
            late.append(True)
            _member(group, "late", "late text", namespace=group.other)
            late.append(_snapshot(group))
        return real(cypher, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(group.store, "execute", execute)
        with pytest.raises(_REFUSED) as refused:
            _resolve(group, "replace", keep)

    assert refused.value.reason == "several_namespaces"
    assert _snapshot(group) == late[1]


async def test_the_background_review_takes_only_the_listed_member_out(
    group: SimpleNamespace,
) -> None:
    """Its partner is retired in another namespace, so the listing shows a lone member."""
    listed = _member(group, "listed", "listed text")
    _member(group, "retired", "retired text", namespace=group.other, memory_retired=True)
    group.store.execute(
        "MATCH (n:Entity {uuid: $u}) SET n.conflict_status = 'pending_llm_review'",
        params={"u": listed},
    )
    before = {row["uuid"]: row["props"] for row in _snapshot(group)}

    class _Service(LifecycleConflictMixin):
        graph_adapter = group.adapter
        llm = object()
        graphiti_client = None

    first = await _Service().confirm_pending_conflicts(limit=1)
    again = await _Service().confirm_pending_conflicts(limit=1)

    assert (first["cleared"], first["errors"]) == (1, 0)
    assert (again["cleared"], again["errors"]) == (0, 0)
    rows = {row["uuid"]: row["props"] for row in _snapshot(group)}
    assert rows.pop(listed)["conflict_status"] == "false_positive"
    before.pop(listed)
    assert rows == before
