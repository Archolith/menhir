"""Online tests for erase-withheld receipts, processing, conflict, queue and todo-link reads.

An erase marker on a node, or an active namespace fence (non-empty ``erasing_ops``), withholds
the text of every memory a read returns: a uuid-addressed row keeps its identity with its text
blanked, and a listing drops the covered row before it can take a page slot. Every read is
exercised on both engines through the shared fixtures.
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from menhir.config import MemorySettings
from menhir.domain.verbatim_skip_status import (
    VERBATIM_SKIPPED_SUBSTAGE,
    effective_processing_row,
    is_verbatim_skipped,
)
from menhir.infrastructure.consolidation_queries_core import ConflictResolveRefused
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.consolidation import (
    FalkorConflictResolveRefused,
)
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.todo_repository import TodoRepository
from menhir.services.lifecycle_service import LifecycleService
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_SEED_NAME = "seed name"
_SEED_CONTENT = "seed content"
_SEED_SUMMARY = "seed summary"
_SEED_ERROR = "seed processing error"
_EPI_NAME = "seed episode"
_EPI_CONTENT = "seed episode content"
_EVIDENCE_KIND = "FILE"
_EVIDENCE_REF = "src/app.py"
_STRUCTURE_ROLE = "file"
_STRUCTURE_PATH = "src/app.py"
_RESOLVED_UUID = str(uuid4())
_LIST_LIMIT = 10
_QUEUE_LIMIT = 50
_STALE_READ_LIMIT = 500
_OLDEST = "1900-01-01T00:00:00+00:00"
_NEXT_OLDEST = "1900-01-02T00:00:00+00:00"
_NEWEST = "2999-01-02T00:00:00+00:00"
_NEXT_NEWEST = "2999-01-01T00:00:00+00:00"


def _at(offset_seconds: int) -> str:
    baseline = datetime(2020, 1, 1, tzinfo=UTC)
    return (baseline + timedelta(seconds=offset_seconds)).isoformat()


@dataclass(frozen=True)
class _Seed:
    """Handles the observers of one seeded read need."""

    uuid: str
    extra: str = ""
    members: tuple[str, ...] = ()


@pytest.fixture
def case(engine: str, store: Any) -> Iterator[SimpleNamespace]:
    base = uuid4().hex[:12]
    case = SimpleNamespace(
        engine=engine,
        store=store,
        adapter=MemoryGraphAdapter(store),
        todos=TodoRepository(store),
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


# --------------------------------------------------------------------------- cleanup and fences
def _cleanup(case: SimpleNamespace) -> None:
    if case.uuids:
        case.store.execute(
            "MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n",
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


# --------------------------------------------------------------------------- seeding helpers
def _new_uuid(case: SimpleNamespace) -> str:
    node_uuid = str(uuid4())
    case.uuids.append(node_uuid)
    return node_uuid


def _scope_props(
    namespace: str | None, group_id: str | None
) -> tuple[str, dict[str, Any]]:
    """The inline property fragment and params for a node's stored ownership fields."""
    parts: list[str] = []
    params: dict[str, Any] = {}
    if namespace is not None:
        parts.append("namespace: $namespace")
        params["namespace"] = namespace
    if group_id is not None:
        parts.append("group_id: $group_id")
        params["group_id"] = group_id
    if not parts:
        return "", {}
    return ", " + ", ".join(parts), params


def _stamp(
    case: SimpleNamespace, param: str, iso: str
) -> tuple[str, dict[str, Any]]:
    """The Cypher expression and params storing *iso* in this engine's own instant form."""
    if case.native:
        return f"${param}", {param: encode_instant(datetime.fromisoformat(iso))}
    return f"datetime(${param})", {param: iso}


def _seed_bare_entity(
    case: SimpleNamespace, *, namespace: str | None, group_id: str | None
) -> str:
    node_uuid = _new_uuid(case)
    scope, scope_params = _scope_props(namespace, group_id)
    at, at_params = _stamp(case, "created_at", _at(0))
    case.store.execute(
        f"CREATE (:Entity {{uuid: $uuid, name: $name, content: $content, summary: $summary, "
        f"scope: 'PERSISTENT', freshness: 'ACTIVE', type: 'TEMPORAL'{scope}, "
        f"created_at: {at}}})",
        params={
            "uuid": node_uuid,
            "name": _SEED_NAME,
            "content": _SEED_CONTENT,
            "summary": _SEED_SUMMARY,
            **scope_params,
            **at_params,
        },
    )
    return node_uuid


def _seed_mentioning_episode(
    case: SimpleNamespace, node_uuid: str, *, namespace: str | None, group_id: str | None
) -> str:
    epi_uuid = _new_uuid(case)
    scope, scope_params = _scope_props(namespace, group_id)
    at, at_params = _stamp(case, "epi_at", _at(1))
    case.store.execute(
        f"MATCH (n:Entity {{uuid: $node_uuid}}) "
        f"CREATE (epi:Episodic {{uuid: $epi_uuid, name: $epi_name, content: $epi_content, "
        f"source: 'test', freshness: 'ACTIVE'{scope}, created_at: {at}}}) "
        "CREATE (epi)-[:MENTIONS]->(n)",
        params={
            "node_uuid": node_uuid,
            "epi_uuid": epi_uuid,
            "epi_name": _EPI_NAME,
            "epi_content": _EPI_CONTENT,
            **scope_params,
            **at_params,
        },
    )
    return epi_uuid


def _seed_receipts(
    case: SimpleNamespace, *, namespace: str | None, group_id: str | None
) -> _Seed:
    """An Entity with a mentioning episode, SUPPORTED_BY evidence and an anchor path."""
    node_uuid = _seed_bare_entity(case, namespace=namespace, group_id=group_id)
    epi_uuid = _seed_mentioning_episode(
        case, node_uuid, namespace=namespace, group_id=group_id
    )
    evidence_uuid = _new_uuid(case)
    anchor_uuid = _new_uuid(case)
    case.store.execute(
        "MATCH (n:Entity {uuid: $node_uuid}) "
        "CREATE (ev:Evidence {uuid: $evidence_uuid, kind: $kind, ref: $ref}) "
        "CREATE (n)-[:SUPPORTED_BY]->(ev) "
        "CREATE (st:Entity {uuid: $anchor_uuid, structure_role: $role, "
        "structure_path: $path}) "
        "CREATE (n)-[:ANCHORED_TO]->(st)",
        params={
            "node_uuid": node_uuid,
            "evidence_uuid": evidence_uuid,
            "anchor_uuid": anchor_uuid,
            "kind": _EVIDENCE_KIND,
            "ref": _EVIDENCE_REF,
            "role": _STRUCTURE_ROLE,
            "path": _STRUCTURE_PATH,
        },
    )
    return _Seed(uuid=node_uuid, extra=epi_uuid)


def _seed_processing_episode(
    case: SimpleNamespace, *, namespace: str | None, state: str = "FAILED"
) -> str:
    epi_uuid = _new_uuid(case)
    scope, scope_params = _scope_props(namespace, namespace)
    at, at_params = _stamp(case, "created_at", _OLDEST)
    case.store.execute(
        f"CREATE (:Episodic {{uuid: $uuid, name: $name, content: $content, "
        f"summary: $summary, source: 'test', processing_state: $state, "
        f"processing_error: $error, resolved_episode_uuid: $resolved{scope}, "
        f"created_at: {at}}})",
        params={
            "uuid": epi_uuid,
            "name": _SEED_NAME,
            "content": _SEED_CONTENT,
            "summary": _SEED_SUMMARY,
            "state": state,
            "error": _SEED_ERROR,
            "resolved": _RESOLVED_UUID,
            **scope_params,
            **at_params,
        },
    )
    return epi_uuid


def _seed_verbatim_client(
    case: SimpleNamespace, *, namespace: str, projection_error: str = _SEED_ERROR
) -> _Seed:
    """A verbatim-skipped client whose evidence projection is still ENRICHING."""
    client_uuid = _new_uuid(case)
    projection_uuid = _new_uuid(case)
    scope, scope_params = _scope_props(namespace, namespace)
    at, at_params = _stamp(case, "created_at", _OLDEST)
    case.store.execute(
        f"CREATE (client:Episodic {{uuid: $client_uuid, name: $name, content: $content, "
        f"source: 'test', processing_state: 'READY', processing_substage: $substage, "
        f"extraction_skipped_for: $projection_uuid{scope}, created_at: {at}}}) "
        f"CREATE (:Episodic {{uuid: $projection_uuid, name: $name, content: $content, "
        f"source: 'test', processing_state: 'ENRICHING', processing_error: $error{scope}, "
        f"created_at: {at}}})",
        params={
            "client_uuid": client_uuid,
            "projection_uuid": projection_uuid,
            "substage": VERBATIM_SKIPPED_SUBSTAGE,
            "name": _SEED_NAME,
            "content": _SEED_CONTENT,
            "error": projection_error,
            **scope_params,
            **at_params,
        },
    )
    return _Seed(uuid=client_uuid, extra=projection_uuid)


def _seed_conflict_group(
    case: SimpleNamespace, *, namespace: str | None, created_at: str
) -> _Seed:
    group_id = f"grp-{uuid4().hex[:12]}"
    members = (_new_uuid(case), _new_uuid(case))
    at, at_params = _stamp(case, "conflict_at", created_at)
    scope, scope_params = _scope_props(namespace, namespace)
    for member_uuid in members:
        case.store.execute(
            f"CREATE (:Entity {{uuid: $uuid, name: $name, content: $content{scope}, "
            f"scope: 'SESSION', freshness: 'ACTIVE', conflict_group_id: $conflict_group_id, "
            f"conflict_status: 'unresolved', conflict_created_at: {at}, "
            f"created_at: {at}}})",
            params={
                "uuid": member_uuid,
                "name": _SEED_NAME,
                "content": _SEED_CONTENT,
                "conflict_group_id": group_id,
                **scope_params,
                **at_params,
            },
        )
    return _Seed(uuid=group_id, members=members)


def _seed_queue_episode(
    case: SimpleNamespace,
    *,
    namespace: str | None,
    created_at: str = _OLDEST,
    state: str = "PENDING",
    lease_at: str | None = None,
    error: str | None = None,
) -> str:
    epi_uuid = _new_uuid(case)
    scope, scope_params = _scope_props(namespace, namespace)
    at, at_params = _stamp(case, "created_at", created_at)
    params: dict[str, Any] = {
        "uuid": epi_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "state": state,
        **scope_params,
        **at_params,
    }
    extras = ""
    if error is not None:
        extras += ", processing_error: $error"
        params["error"] = error
    if lease_at is not None:
        lease_expr, lease_params = _stamp(case, "lease_at", lease_at)
        extras += f", processing_lease_expires_at: {lease_expr}"
        params.update(lease_params)
    case.store.execute(
        f"CREATE (:Episodic {{uuid: $uuid, name: $name, content: $content, "
        f"source: 'test', processing_state: $state{scope}, created_at: {at}{extras}}})",
        params=params,
    )
    return epi_uuid


def _seed_todo_link(case: SimpleNamespace, *, namespace: str | None) -> _Seed:
    todo_uuid = _new_uuid(case)
    memory_uuid = _new_uuid(case)
    at, at_params = _stamp(case, "created_at", _OLDEST)
    todo_scope, todo_params = _scope_props(namespace, None)
    memory_scope, memory_params = _scope_props(namespace, namespace)
    case.store.execute(
        f"CREATE (t:Todo {{uuid: $todo_uuid, title: 'a todo'{todo_scope}, "
        f"status: 'open'}}) "
        f"CREATE (m:Entity {{uuid: $memory_uuid, name: $name, content: $content, "
        f"scope: 'PERSISTENT', freshness: 'ACTIVE'{memory_scope}, created_at: {at}}}) "
        "CREATE (m)-[:MENTIONS_TODO]->(t)",
        params={
            "todo_uuid": todo_uuid,
            "memory_uuid": memory_uuid,
            "name": _SEED_NAME,
            "content": _SEED_CONTENT,
            **todo_params,
            **memory_params,
            **at_params,
        },
    )
    return _Seed(uuid=todo_uuid, extra=memory_uuid)


# --------------------------------------------------------------------------- phase readers
def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _unscoped(case: SimpleNamespace) -> SimpleNamespace:
    """A view of *case* whose reads cover every silo (``namespace=None`` is unscoped)."""
    return SimpleNamespace(**{**vars(case), "namespace": None})


def _seed_receipts_read(case: SimpleNamespace) -> _Seed:
    return _seed_receipts(case, namespace=case.namespace, group_id=case.namespace)


def _seed_processing_read(case: SimpleNamespace) -> _Seed:
    return _Seed(uuid=_seed_processing_episode(case, namespace=case.namespace))


def _seed_conflicts_read(case: SimpleNamespace) -> _Seed:
    return _seed_conflict_group(case, namespace=case.namespace, created_at=_at(0))


def _seed_queue_read(case: SimpleNamespace) -> _Seed:
    return _Seed(uuid=_seed_queue_episode(case, namespace=case.namespace))


def _seed_stale_queue_read(case: SimpleNamespace) -> _Seed:
    return _Seed(
        uuid=_seed_queue_episode(
            case,
            namespace=case.namespace,
            state="ENRICHING",
            lease_at=_at(1),
            error=_SEED_ERROR,
        )
    )


def _seed_todo_read(case: SimpleNamespace) -> _Seed:
    return _seed_todo_link(case, namespace=case.namespace)


def _observe_receipts(case: SimpleNamespace, seed: _Seed) -> str | None:
    row = case.adapter.fetch_node_receipts(seed.uuid, namespace=case.namespace)
    if row is None or row.get("withheld"):
        return None
    return _text(row.get("name"))


def _observe_processing(case: SimpleNamespace, seed: _Seed) -> str | None:
    row = case.adapter.fetch_episode_processing(seed.uuid)
    return None if row is None else _text(row.get("name"))


def _observe_processing_batch(case: SimpleNamespace, seed: _Seed) -> str | None:
    rows = case.adapter.fetch_episode_processing_batch([seed.uuid])
    return None if not rows else _text(rows[0].get("name"))


def _conflict_member_name(
    case: SimpleNamespace,
    seed: _Seed,
    *,
    include_all_members: bool,
    group_id: str | None = None,
) -> str | None:
    rows = case.adapter.list_conflict_groups(
        status="unresolved",
        namespace=case.namespace,
        limit=_LIST_LIMIT,
        include_all_members=include_all_members,
        group_id=group_id,
    )
    for row in rows:
        if str(row.get("group_id")) != seed.uuid:
            continue
        for member in row.get("members") or []:
            name = _text(member.get("name"))
            if name is not None:
                return name
        return None
    return None


def _observe_conflicts(case: SimpleNamespace, seed: _Seed) -> str | None:
    return _conflict_member_name(case, seed, include_all_members=False)


def _observe_conflicts_all_members(case: SimpleNamespace, seed: _Seed) -> str | None:
    return _conflict_member_name(case, seed, include_all_members=True)


def _observe_conflict_lookup(case: SimpleNamespace, seed: _Seed) -> str | None:
    return _conflict_member_name(case, seed, include_all_members=False, group_id=seed.uuid)


def _observe_queue(case: SimpleNamespace, seed: _Seed) -> str | None:
    rows = case.adapter.list_episode_processing(
        namespace=case.namespace, limit=_QUEUE_LIMIT
    )
    for row in rows:
        if row.get("uuid") == seed.uuid:
            return _text(row.get("name"))
    return None


def _observe_stale_queue(case: SimpleNamespace, seed: _Seed) -> str | None:
    rows = case.adapter.fetch_stale_enriching_episodes(limit=_STALE_READ_LIMIT)
    for row in rows:
        if row.get("uuid") == seed.uuid:
            return _text(row.get("name"))
    return None


def _observe_todo_links(case: SimpleNamespace, seed: _Seed) -> str | None:
    namespaces = None if case.namespace is None else [case.namespace]
    rows = case.todos.todo_inbound_links(seed.uuid, namespaces=namespaces)
    for row in rows:
        if row.get("memory_uuid") == seed.extra:
            return _text(row.get("memory_name"))
    return None


_PHASE_READS: dict[
    str,
    tuple[
        Callable[[SimpleNamespace], _Seed],
        Callable[[SimpleNamespace, _Seed], str | None],
    ],
] = {
    "receipts": (_seed_receipts_read, _observe_receipts),
    "processing": (_seed_processing_read, _observe_processing),
    "processing_batch": (_seed_processing_read, _observe_processing_batch),
    "conflicts": (_seed_conflicts_read, _observe_conflicts),
    "conflicts_all_members": (_seed_conflicts_read, _observe_conflicts_all_members),
    "queue": (_seed_queue_read, _observe_queue),
    "stale_queue": (_seed_stale_queue_read, _observe_stale_queue),
    "todo_links": (_seed_todo_read, _observe_todo_links),
}
_PHASE_STATES = ("clear", "fenced", "released", "other_fenced")


@pytest.mark.parametrize("read", sorted(_PHASE_READS))
@pytest.mark.parametrize("phase", _PHASE_STATES)
def test_each_read_withholds_text_only_while_its_namespace_erase_holds_the_fence(
    case: SimpleNamespace, read: str, phase: str
) -> None:
    seed_read, observe = _PHASE_READS[read]
    seed = seed_read(case)
    if phase == "fenced":
        _set_fence(case, case.namespace, _active_ops())
    elif phase == "released":
        _set_fence(case, case.namespace, _active_ops())
        _set_fence(case, case.namespace, [])
    elif phase == "other_fenced":
        _set_fence(case, case.other_namespace, _active_ops())

    observed = observe(case, seed)

    if phase == "fenced":
        assert observed is None, (read, observed)
    else:
        assert observed == _SEED_NAME, (read, phase, observed)


# --------------------------------------------------------------------------- receipts
def test_receipts_row_carries_episode_evidence_and_anchor_paths_when_clear(
    case: SimpleNamespace,
) -> None:
    seed = _seed_receipts(
        case, namespace=case.namespace, group_id=case.namespace
    )

    row = case.adapter.fetch_node_receipts(seed.uuid, namespace=case.namespace)

    assert row is not None
    assert row["uuid"] == seed.uuid
    assert row.get("withheld") is None
    assert row["name"] == _SEED_NAME
    assert row["view_kind"] is None
    assert [episode["uuid"] for episode in row["episodes"]] == [seed.extra]
    assert [episode["content"] for episode in row["episodes"]] == [_EPI_CONTENT]
    assert row["evidence"] == [{"kind": _EVIDENCE_KIND, "ref": _EVIDENCE_REF}]
    assert row["anchor_paths"] == [_STRUCTURE_PATH]


@pytest.mark.parametrize(
    ("covered_by", "reason"),
    [("marker", "erased"), ("fence", "erase_in_progress")],
)
def test_receipts_row_is_withheld_with_its_text_blanked(
    case: SimpleNamespace, covered_by: str, reason: str
) -> None:
    seed = _seed_receipts(
        case, namespace=case.namespace, group_id=case.namespace
    )
    if covered_by == "marker":
        _add_marker(case, seed.uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    row = case.adapter.fetch_node_receipts(seed.uuid, namespace=case.namespace)

    assert row is not None
    assert row["uuid"] == seed.uuid
    assert row["withheld"] == reason
    assert row["name"] is None
    assert row["view_kind"] is None
    assert row["episodes"] == []
    assert row["evidence"] == []
    assert row["anchor_paths"] == []


def test_receipts_list_only_clear_episodes(case: SimpleNamespace) -> None:
    seed = _seed_receipts(
        case, namespace=case.namespace, group_id=case.namespace
    )
    marked_episode = _seed_mentioning_episode(
        case, seed.uuid, namespace=case.namespace, group_id=case.namespace
    )
    _add_marker(case, marked_episode)

    row = case.adapter.fetch_node_receipts(seed.uuid, namespace=case.namespace)

    assert row is not None
    assert row.get("withheld") is None
    assert [episode["uuid"] for episode in row["episodes"]] == [seed.extra]


def test_receipts_node_whose_only_episode_is_marked_keeps_its_row(
    case: SimpleNamespace,
) -> None:
    node_uuid = _seed_bare_entity(
        case, namespace=case.namespace, group_id=case.namespace
    )
    marked_episode = _seed_mentioning_episode(
        case, node_uuid, namespace=case.namespace, group_id=case.namespace
    )
    _add_marker(case, marked_episode)

    row = case.adapter.fetch_node_receipts(node_uuid, namespace=case.namespace)

    assert row is not None
    assert row.get("withheld") is None
    assert row["name"] == _SEED_NAME
    assert row["episodes"] == []


def test_receipts_node_outside_the_fenced_default_silo_keeps_its_row(
    case: SimpleNamespace,
) -> None:
    node_uuid = _seed_bare_entity(
        case, namespace=case.namespace, group_id=case.namespace
    )
    _set_fence(case, "default", _active_ops())

    row = case.adapter.fetch_node_receipts(node_uuid, namespace=case.namespace)

    assert row is not None
    assert row.get("withheld") is None
    assert row["name"] == _SEED_NAME
    assert row["episodes"] == []


@pytest.mark.parametrize(
    ("namespace", "group_id"),
    [(None, None), ("", ""), ("default", "default")],
    ids=["missing", "empty", "default"],
)
def test_default_silo_fence_covers_every_stored_spelling(
    case: SimpleNamespace, namespace: str | None, group_id: str | None
) -> None:
    node_uuid = _seed_bare_entity(case, namespace=namespace, group_id=group_id)
    _set_fence(case, "default", _active_ops())

    covered = case.adapter.fetch_node_receipts(node_uuid, namespace=None)

    assert covered is not None
    assert covered.get("withheld") == "erase_in_progress"
    assert covered["name"] is None

    _set_fence(case, "default", [])
    clear = case.adapter.fetch_node_receipts(node_uuid, namespace=None)

    assert clear is not None
    assert clear.get("withheld") is None
    assert clear["name"] == _SEED_NAME


@pytest.mark.parametrize("stored", [None, "", "default"], ids=["missing", "empty", "default"])
def test_default_silo_fence_hides_text_from_every_other_read(
    case: SimpleNamespace, stored: str | None
) -> None:
    """A fence on 'default' covers the missing, '' and 'default' spellings of every read."""
    processing = _Seed(uuid=_seed_processing_episode(case, namespace=stored))
    conflict = _seed_conflict_group(case, namespace=stored, created_at=_at(0))
    queue_episode = _Seed(uuid=_seed_queue_episode(case, namespace=stored))
    stale_episode = _Seed(
        uuid=_seed_queue_episode(
            case, namespace=stored, state="ENRICHING", lease_at=_at(1), error=_SEED_ERROR
        )
    )
    reads = (
        ("processing", processing, _observe_processing),
        ("conflicts", conflict, _observe_conflicts),
        ("conflict_lookup", conflict, _observe_conflict_lookup),
        ("queue", queue_episode, _observe_queue),
        ("stale_queue", stale_episode, _observe_stale_queue),
        ("todo_links", _seed_todo_link(case, namespace=stored), _observe_todo_links),
    )
    # The stored spelling names no silo a caller can ask for, so the reads run unscoped:
    # the fence still keys off the node's own silo key, which is 'default' for all three.
    unscoped = _unscoped(case)

    for read, seed, observe in reads:
        assert observe(unscoped, seed) == _SEED_NAME, (read, stored)

    _set_fence(case, "default", _active_ops())

    for read, seed, observe in reads:
        assert observe(unscoped, seed) is None, (read, stored)


# --------------------------------------------------------------------------- processing status
def test_processing_status_rows_withhold_text_and_keep_state(
    case: SimpleNamespace,
) -> None:
    epi_uuid = _seed_processing_episode(case, namespace=case.namespace)

    clear = case.adapter.fetch_episode_processing(epi_uuid)

    assert clear is not None
    assert clear["name"] == _SEED_NAME
    assert clear["content"] == _SEED_CONTENT
    assert clear["summary"] == _SEED_SUMMARY
    assert clear["processing_error"] == _SEED_ERROR
    assert not clear["erased_or_marked"]

    _set_fence(case, case.namespace, _active_ops())

    covered = case.adapter.fetch_episode_processing(epi_uuid)

    assert covered is not None
    assert covered["name"] is None
    assert covered["content"] is None
    assert covered["summary"] is None
    assert covered["processing_error"] is None
    assert covered["processing_state"] == "FAILED"
    assert covered["resolved_episode_uuid"] == _RESOLVED_UUID
    assert covered["erased_or_marked"]

    batch = case.adapter.fetch_episode_processing_batch([epi_uuid])

    assert len(batch) == 1
    assert batch[0]["name"] is None
    assert batch[0]["processing_error"] is None
    assert batch[0]["processing_state"] == "FAILED"
    assert batch[0]["resolved_episode_uuid"] == _RESOLVED_UUID
    assert batch[0]["erased_or_marked"]


def test_verbatim_skipped_client_hides_the_projection_error_while_covered(
    case: SimpleNamespace,
) -> None:
    seed = _seed_verbatim_client(case, namespace=case.namespace)

    clear_row = case.adapter.fetch_episode_processing(seed.uuid)

    assert clear_row is not None
    assert is_verbatim_skipped(clear_row)
    clear_effective = effective_processing_row(clear_row)
    assert clear_effective is not None
    assert clear_effective["processing_state"] == "ENRICHING"
    assert clear_effective["processing_error"] == _SEED_ERROR

    _set_fence(case, case.namespace, _active_ops())

    covered_row = case.adapter.fetch_episode_processing(seed.uuid)

    assert covered_row is not None
    covered_effective = effective_processing_row(covered_row)
    assert covered_effective is not None
    assert covered_effective["processing_state"] == "ENRICHING"
    assert covered_effective["processing_error"] is None


# --------------------------------------------------------------------------- conflicts
@pytest.mark.parametrize("include_all_members", [False, True])
def test_conflict_listing_drops_a_fenced_group_without_group_id(
    case: SimpleNamespace, include_all_members: bool
) -> None:
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )

    clear_rows = case.adapter.list_conflict_groups(
        status="unresolved",
        namespace=case.namespace,
        limit=_LIST_LIMIT,
        include_all_members=include_all_members,
    )

    assert [row["group_id"] for row in clear_rows] == [seed.uuid]
    assert {member["name"] for member in clear_rows[0]["members"]} == {_SEED_NAME}
    assert {member["content"] for member in clear_rows[0]["members"]} == {
        _SEED_CONTENT
    }

    _set_fence(case, case.namespace, _active_ops())

    fenced_rows = case.adapter.list_conflict_groups(
        status="unresolved",
        namespace=case.namespace,
        limit=_LIST_LIMIT,
        include_all_members=include_all_members,
    )

    assert fenced_rows == []


def test_conflict_group_lookup_keeps_fenced_members_with_text_blanked(
    case: SimpleNamespace,
) -> None:
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )

    clear_rows = case.adapter.list_conflict_groups(
        status="unresolved",
        namespace=case.namespace,
        limit=1,
        group_id=seed.uuid,
    )

    assert len(clear_rows) == 1
    assert {member["name"] for member in clear_rows[0]["members"]} == {_SEED_NAME}

    _set_fence(case, case.namespace, _active_ops())

    covered_rows = case.adapter.list_conflict_groups(
        status="unresolved",
        namespace=case.namespace,
        limit=1,
        group_id=seed.uuid,
    )

    assert len(covered_rows) == 1
    members = covered_rows[0]["members"]
    assert sorted(str(member["uuid"]) for member in members) == sorted(seed.members)
    for member in members:
        assert member["status"] == "unresolved"
        assert member["scope"] == "SESSION"
        assert member["node_created_at"] is not None
        assert member["name"] is None
        assert member["content"] is None


def test_conflict_review_leaves_a_mixed_group_alone_while_one_side_is_fenced(
    case: SimpleNamespace,
) -> None:
    """A group spanning two silos is not cleared because an erase hides one side of it."""
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_OLDEST
    )
    visible_uuid = seed.members[0]
    case.store.execute(
        "MATCH (n:Entity {uuid: $uuid}) SET n.namespace = $namespace, n.group_id = $namespace",
        params={"uuid": visible_uuid, "namespace": case.other_namespace},
    )
    _set_fence(case, case.namespace, _active_ops())
    before = _member_rows(case, seed.members)

    listed = case.adapter.list_conflict_groups(
        status="unresolved", limit=1, oldest_first=True, include_all_members=True
    )
    assert [m["uuid"] for m in listed[0]["members"]] == [visible_uuid]
    whole = case.adapter.list_conflict_groups(
        status=None, limit=1, group_id=seed.uuid, include_all_members=True
    )
    names = {str(m["uuid"]): m["name"] for m in whole[0]["members"]}
    assert names == {visible_uuid: _SEED_NAME, seed.members[1]: None}

    llm = SimpleNamespace(confirm_contradiction=AsyncMock(return_value=True))
    service = LifecycleService(
        graph_adapter=case.adapter,
        graphiti_client=SimpleNamespace(),
        llm=llm,
        settings=MemorySettings(),
    )
    result = asyncio.run(service.confirm_pending_conflicts(limit=1, status="unresolved"))

    assert result["cleared"] == 0
    llm.confirm_contradiction.assert_not_awaited()
    assert _member_rows(case, seed.members) == before


def test_conflict_listing_limit_skips_a_fenced_newest_group(
    case: SimpleNamespace,
) -> None:
    _seed_conflict_group(case, namespace=case.other_namespace, created_at=_NEWEST)
    visible = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_NEXT_NEWEST
    )
    _set_fence(case, case.other_namespace, _active_ops())

    rows = case.adapter.list_conflict_groups(status="unresolved", limit=1)

    assert [row["group_id"] for row in rows] == [visible.uuid]


def test_resolve_conflict_tool_dry_run_under_a_fence_hides_member_text(
    case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.mcp.tools.conflict.resolve_conflict import ResolveConflictTool

    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )
    _set_fence(case, case.namespace, _active_ops())

    async def list_conflict_groups(**kwargs: Any) -> list[dict[str, Any]]:
        return case.adapter.list_conflict_groups(**kwargs)

    backend = SimpleNamespace(list_conflict_groups=list_conflict_groups)
    tool = ResolveConflictTool()
    monkeypatch.setattr(tool, "get_backend", lambda: backend)

    raw = asyncio.run(
        tool.endpoint(
            group_id=seed.uuid,
            action="keep_both",
            dry_run=True,
            namespace=case.namespace,
        )
    )

    payload = json.loads(raw)
    assert payload["dry_run"] is True
    assert payload["group_id"] == seed.uuid
    assert payload["nodes_resolved"] == len(seed.members)
    assert _SEED_NAME not in raw
    assert _SEED_CONTENT not in raw


# --------------------------------------------------------------------------- conflict writes
def _member_rows(case: SimpleNamespace, member_uuids: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in case.store.execute(
            "MATCH (n:Entity) WHERE n.uuid IN $uuids "
            "RETURN n.uuid AS uuid, n.conflict_status AS conflict_status, "
            "n.conflict_group_id AS conflict_group_id, n.content AS content "
            "ORDER BY n.uuid",
            params={"uuids": list(member_uuids)},
        )
    ]


def test_keep_both_succeeds_under_an_active_fence_and_keeps_content(
    case: SimpleNamespace,
) -> None:
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )
    _set_fence(case, case.namespace, _active_ops())

    result = case.adapter.resolve_conflict_group(
        seed.uuid, "keep_both", namespace=case.namespace
    )

    assert result["resolved"] == len(seed.members)
    rows = _member_rows(case, seed.members)
    assert {row["conflict_status"] for row in rows} == {"resolved"}
    assert {row["conflict_group_id"] for row in rows} == {None}
    assert {row["content"] for row in rows} == {_SEED_CONTENT}


def test_replace_is_refused_under_an_active_fence_and_changes_nothing(
    case: SimpleNamespace,
) -> None:
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )
    keep_uuid, remove_uuid = seed.members
    before = _member_rows(case, seed.members)
    _set_fence(case, case.namespace, _active_ops())

    with pytest.raises((ConflictResolveRefused, FalkorConflictResolveRefused)) as refused:
        case.adapter.resolve_conflict_group(
            seed.uuid,
            "replace",
            keep_uuid=keep_uuid,
            remove_uuid=remove_uuid,
            namespace=case.namespace,
        )

    assert refused.value.reason == "erasure_fence"
    assert _member_rows(case, seed.members) == before


def test_promoted_member_refusal_withholds_its_name_under_a_fence(
    case: SimpleNamespace,
) -> None:
    seed = _seed_conflict_group(
        case, namespace=case.namespace, created_at=_at(0)
    )
    keep_uuid, remove_uuid = seed.members
    case.store.execute(
        "MATCH (n:Entity {uuid: $uuid}) SET n.scope = 'PROMOTED'",
        params={"uuid": remove_uuid},
    )
    _set_fence(case, case.namespace, _active_ops())

    with pytest.raises(ValueError, match="Refusing to GONE PROMOTED") as refused:
        case.adapter.resolve_conflict_group(
            seed.uuid,
            "replace",
            keep_uuid=keep_uuid,
            remove_uuid=remove_uuid,
            namespace=case.namespace,
        )

    assert remove_uuid in str(refused.value)
    assert _SEED_NAME not in str(refused.value)


# --------------------------------------------------------------------------- queue reads
def test_queue_listing_limit_skips_a_fenced_first_row(case: SimpleNamespace) -> None:
    _seed_queue_episode(
        case, namespace=case.other_namespace, created_at=_OLDEST
    )
    visible = _seed_queue_episode(
        case, namespace=case.namespace, created_at=_NEXT_OLDEST
    )
    _set_fence(case, case.other_namespace, _active_ops())

    rows = case.adapter.list_episode_processing(limit=1)

    assert [row["uuid"] for row in rows] == [visible]


def test_stale_enriching_read_keeps_a_fenced_row_without_its_text(
    case: SimpleNamespace,
) -> None:
    epi_uuid = _seed_queue_episode(
        case,
        namespace=case.namespace,
        state="ENRICHING",
        lease_at=_at(1),
        error=_SEED_ERROR,
    )

    clear = [
        row
        for row in case.adapter.fetch_stale_enriching_episodes(
            limit=_STALE_READ_LIMIT
        )
        if row.get("uuid") == epi_uuid
    ]

    assert len(clear) == 1
    assert clear[0]["name"] == _SEED_NAME
    assert clear[0]["processing_error"] == _SEED_ERROR

    _set_fence(case, case.namespace, _active_ops())

    covered = [
        row
        for row in case.adapter.fetch_stale_enriching_episodes(
            limit=_STALE_READ_LIMIT
        )
        if row.get("uuid") == epi_uuid
    ]

    assert len(covered) == 1
    assert covered[0]["processing_state"] == "ENRICHING"
    assert covered[0]["source"] == "test"
    assert covered[0].get("name") is None
    assert covered[0].get("processing_error") is None

    _set_fence(case, case.namespace, [])

    released = [
        row
        for row in case.adapter.fetch_stale_enriching_episodes(
            limit=_STALE_READ_LIMIT
        )
        if row.get("uuid") == epi_uuid
    ]

    assert len(released) == 1
    assert released[0]["name"] == _SEED_NAME
    assert released[0]["processing_error"] == _SEED_ERROR
