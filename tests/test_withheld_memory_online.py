"""Online tests for erase-withheld memory reads on both graph engines (#884, ADR 0028).

A finished erase marker or an active namespace fence withholds one memory fetched by uuid, and the
scope and type lists drop marked and fenced rows before applying their limit.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.withheld_memory import fetch_memory_row
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_ENTITY = "Entity"
_EPISODIC = "Episodic"
_LABELS = (_ENTITY, _EPISODIC)
_LIST_LIMIT = 3
_SEED_NAME = "seed name"
_SEED_CONTENT = "seed content"
_SEED_SUMMARY = "seed summary"


def _at(offset_seconds: int) -> str:
    baseline = datetime(2020, 1, 1, tzinfo=UTC)
    return (baseline + timedelta(seconds=offset_seconds)).isoformat()


@pytest.fixture
def case(engine: str, store: Any) -> Iterator[SimpleNamespace]:
    base = uuid4().hex[:12]
    case = SimpleNamespace(
        engine=engine,
        store=store,
        adapter=MemoryGraphAdapter(store),
        native=build_graph_backend(store).dialect.native,
        namespace=f"wh-{base}",
        other_namespace=f"wx-{base}",
        uuids=[],
        marker_subjects=[],
        fences={},
    )
    try:
        yield case
    finally:
        _cleanup(case)


def _cleanup(case: SimpleNamespace) -> None:
    if case.uuids:
        case.store.execute(
            "MATCH (n) WHERE n.uuid IN $uuids AND (n:Entity OR n:Episodic) DETACH DELETE n",
            params={"uuids": case.uuids},
        )
    if case.marker_subjects:
        case.store.execute(
            "MATCH (m:ErasureMarker) WHERE m.subject_uuid IN $subjects DETACH DELETE m",
            params={"subjects": case.marker_subjects},
        )
    for key, original in case.fences.items():
        if original is None:
            case.store.execute(
                "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) DELETE f",
                params={"key": key},
            )
        else:
            case.store.execute(
                "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) "
                "SET f.erasing_ops = $ops",
                params={"key": key, "ops": original},
            )


def _set_fence(case: SimpleNamespace, key: str, erasing_ops: list[str]) -> None:
    if key not in case.fences:
        existing = case.store.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) "
            "RETURN f.erasing_ops AS ops",
            params={"key": key},
        )
        case.fences[key] = list(existing[0].get("ops") or []) if existing else None
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "SET f.erasing_ops = $ops",
        params={"key": key, "ops": list(erasing_ops)},
    )


def _active_ops() -> list[str]:
    return [f"op-{uuid4().hex}"]


def _add_marker(case: SimpleNamespace, subject_uuid: str) -> None:
    case.store.execute(
        "CREATE (:ErasureMarker {subject_uuid: $u})",
        params={"u": subject_uuid},
    )
    case.marker_subjects.append(subject_uuid)


def _seed_node(
    case: SimpleNamespace,
    *,
    label: str = _ENTITY,
    namespace: str | None = None,
    group_id: str | None = None,
    created_at: str | None = None,
    scope: str = "PERSISTENT",
    memory_type: str | None = "TEMPORAL",
) -> str:
    node_uuid = str(uuid4())
    case.uuids.append(node_uuid)
    instant = created_at or _at(0)
    if case.native:
        created_value = encode_instant(instant)
        created_expr = "$created_at"
    else:
        created_value = instant
        created_expr = "datetime($created_at)"
    fields = [
        "uuid: $uuid",
        "name: $name",
        "content: $content",
        "summary: $summary",
        "scope: $scope",
        "freshness: 'ACTIVE'",
        "status: 'open'",
        f"created_at: {created_expr}",
    ]
    params: dict[str, Any] = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "summary": _SEED_SUMMARY,
        "scope": scope,
        "created_at": created_value,
    }
    if namespace is not None:
        fields.append("namespace: $namespace")
        params["namespace"] = namespace
    if group_id is not None:
        fields.append("group_id: $group_id")
        params["group_id"] = group_id
    if memory_type is not None:
        fields.append("type: $memory_type")
        params["memory_type"] = memory_type
    case.store.execute(f"CREATE (n:{label} {{{', '.join(fields)}}})", params=params)
    return node_uuid


def _assert_withheld(
    case: SimpleNamespace,
    node_uuid: str,
    namespaces: tuple[str | None, ...],
    reason: str,
) -> None:
    for namespace in namespaces:
        row = fetch_memory_row(case.store, node_uuid, namespace)
        assert row is not None, (node_uuid, namespace)
        assert row["uuid"] == node_uuid
        assert row.get("withheld") == reason
        for field in ("name", "content", "summary"):
            assert row.get(field) is None, (field, row.get(field))


def _assert_shown(
    case: SimpleNamespace,
    node_uuid: str,
    namespaces: tuple[str | None, ...],
) -> None:
    for namespace in namespaces:
        row = fetch_memory_row(case.store, node_uuid, namespace)
        assert row is not None, (node_uuid, namespace)
        assert row["uuid"] == node_uuid
        assert row.get("withheld") is None
        assert row.get("name") == _SEED_NAME
        assert row.get("content") == _SEED_CONTENT
        assert row.get("summary") == _SEED_SUMMARY


@pytest.mark.parametrize("label", _LABELS)
def test_erasure_marker_withholds_entity_and_episodic_text(
    case: SimpleNamespace, label: str
) -> None:
    node_uuid = _seed_node(
        case, label=label, namespace=case.namespace, group_id=case.namespace
    )
    _add_marker(case, node_uuid)

    _assert_withheld(case, node_uuid, (case.namespace, None), "erased")


@pytest.mark.parametrize("label", _LABELS)
def test_active_named_fence_withholds_entity_and_episodic_text(
    case: SimpleNamespace, label: str
) -> None:
    node_uuid = _seed_node(
        case, label=label, namespace=case.namespace, group_id=case.namespace
    )
    _set_fence(case, case.namespace, _active_ops())

    _assert_withheld(case, node_uuid, (case.namespace, None), "erase_in_progress")


@pytest.mark.parametrize("label", _LABELS)
def test_active_default_fence_withholds_legacy_blank_group_nodes(
    case: SimpleNamespace, label: str
) -> None:
    node_uuid = _seed_node(case, label=label, group_id="")
    _set_fence(case, "default", _active_ops())

    _assert_withheld(case, node_uuid, ("default", None), "erase_in_progress")


@pytest.mark.parametrize("label", _LABELS)
def test_active_named_fence_withholds_group_id_only_nodes(
    case: SimpleNamespace, label: str
) -> None:
    node_uuid = _seed_node(case, label=label, group_id=case.namespace)
    _set_fence(case, case.namespace, _active_ops())

    _assert_withheld(case, node_uuid, (case.namespace, None), "erase_in_progress")


@pytest.mark.parametrize("label", _LABELS)
@pytest.mark.parametrize("fence_state", ["idle", "missing"])
def test_idle_or_missing_fence_shows_text(
    case: SimpleNamespace, label: str, fence_state: str
) -> None:
    node_uuid = _seed_node(
        case, label=label, namespace=case.namespace, group_id=case.namespace
    )
    if fence_state == "idle":
        _set_fence(case, case.namespace, [])

    _assert_shown(case, node_uuid, (case.namespace, None))


@pytest.mark.parametrize("label", _LABELS)
def test_another_namespaces_active_fence_has_no_effect(
    case: SimpleNamespace, label: str
) -> None:
    node_uuid = _seed_node(
        case, label=label, namespace=case.namespace, group_id=case.namespace
    )
    _set_fence(case, case.other_namespace, _active_ops())

    _assert_shown(case, node_uuid, (case.namespace, None))
    assert fetch_memory_row(case.store, node_uuid, case.other_namespace) is None


def _list_rows(
    case: SimpleNamespace, read: str, scope: str, memory_type: str
) -> list[dict[str, Any]]:
    if read == "scope":
        return case.adapter.fetch_memories_by_scope(
            scope, limit=_LIST_LIMIT, namespace=None
        )
    return case.adapter.fetch_memories_by_type(
        memory_type, limit=_LIST_LIMIT, namespace=None
    )


@pytest.mark.parametrize("read", ["scope", "type"])
def test_lists_skip_withheld_rows_and_still_fill_the_limit(
    case: SimpleNamespace, read: str
) -> None:
    scope = f"PERSISTENT-{uuid4().hex[:8]}"
    memory_type = f"TEMPORAL-{uuid4().hex[:8]}"
    visible = [
        _seed_node(
            case,
            namespace=case.namespace,
            group_id=case.namespace,
            created_at=_at(index),
            scope=scope,
            memory_type=memory_type,
        )
        for index in range(_LIST_LIMIT + 1)
    ]
    marked = [
        _seed_node(
            case,
            namespace=case.namespace,
            group_id=case.namespace,
            created_at=_at(100 + index),
            scope=scope,
            memory_type=memory_type,
        )
        for index in range(_LIST_LIMIT)
    ]
    for node_uuid in marked:
        _add_marker(case, node_uuid)
    fenced = [
        _seed_node(
            case,
            namespace=case.other_namespace,
            group_id=case.other_namespace,
            created_at=_at(200 + index),
            scope=scope,
            memory_type=memory_type,
        )
        for index in range(_LIST_LIMIT - 1)
    ]
    _set_fence(case, case.other_namespace, _active_ops())

    rows = _list_rows(case, read, scope, memory_type)

    returned = [row["uuid"] for row in rows]
    withheld = set(marked) | set(fenced)
    assert len(returned) == _LIST_LIMIT
    assert set(returned) == set(visible[-_LIST_LIMIT:])
    assert set(returned).isdisjoint(withheld)
