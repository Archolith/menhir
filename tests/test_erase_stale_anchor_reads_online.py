"""Online tests: erase in progress hides the stale-anchor reads on both engines.

An erase covers a row while an ``ErasureMarker`` names the memory the row belongs to or its
namespace's ``EvidenceNamespaceFence`` holds an erasing operation. The stale-anchor list, the
receipt listing and the latest-receipt read must never return a covered row, and a covered row
must not take the page slot a limit keeps. Every case runs against Neo4j and FalkorDB through
the shared fixtures.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_EXPECTED = {
    "clear": True,
    "fenced": False,
    "marked": False,
    "other_namespace_fenced": True,
    "released": True,
}


@pytest.fixture
def case(engine: str, store: Any) -> Iterator[SimpleNamespace]:
    base = uuid4().hex[:12]
    case = SimpleNamespace(
        store=store,
        native=engine == "falkor",
        backend=build_graph_backend(store),
        adapter=MemoryGraphAdapter(store),
        project=f"proj-{base}",
        path="src/stale_probe.py",
        namespace=f"esa-{base}",
        other_namespace=f"esx-{base}",
        secret=f"secret{uuid4().hex[:12]}",
        uuids=[],
        marker_subjects=[],
        fences={},
    )
    try:
        yield case
    finally:
        _cleanup(case)


def _cleanup(case: SimpleNamespace) -> None:
    case.store.execute(
        "MATCH (n) WHERE n.uuid IN $ids OR n.memory_uuid IN $ids DETACH DELETE n",
        params={"ids": case.uuids},
    )
    case.store.execute(
        "MATCH (m:ErasureMarker) WHERE m.subject_uuid IN $ids DETACH DELETE m",
        params={"ids": case.marker_subjects},
    )
    for key, original in case.fences.items():
        if original is None:
            case.store.execute(
                "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) DELETE f",
                params={"key": key},
            )
        else:
            case.store.execute(
                "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) SET f.erasing_ops = $ops",
                params={"key": key, "ops": original},
            )


def _set_fence(case: SimpleNamespace, key: str, ops: list[str]) -> None:
    if key not in case.fences:
        rows = case.store.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) RETURN f.erasing_ops AS ops",
            params={"key": key},
        )
        case.fences[key] = list(rows[0].get("ops") or []) if rows else None
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) SET f.erasing_ops = $ops",
        params={"key": key, "ops": ops},
    )


def _fence(case: SimpleNamespace, key: str) -> None:
    _set_fence(case, key, [f"op-{uuid4().hex}"])


def _mark(case: SimpleNamespace, subject: str) -> None:
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": subject})
    case.marker_subjects.append(subject)


def _unmark(case: SimpleNamespace, subject: str) -> None:
    case.store.execute(
        "MATCH (m:ErasureMarker {subject_uuid: $u}) DELETE m", params={"u": subject}
    )


def _new_uuid(case: SimpleNamespace) -> str:
    node_uuid = str(uuid4())
    case.uuids.append(node_uuid)
    return node_uuid


def _instant(case: SimpleNamespace, key: str) -> str:
    """The parameter ``key`` stored the way this engine keeps an instant."""
    return f"${key}" if case.native else f"datetime(${key})"


def _values(case: SimpleNamespace, values: dict[str, datetime]) -> dict[str, Any]:
    return {
        key: encode_instant(moment) if case.native else moment.isoformat()
        for key, moment in values.items()
    }


def _anchored_memory(
    case: SimpleNamespace, namespace: str, *, minutes: int = 0
) -> str:
    """A memory anchored to a changed file, ``minutes`` older or newer among several."""
    memory = _new_uuid(case)
    file_uuid = _new_uuid(case)
    now = datetime.now(UTC)
    times = {
        "dirty_at": now - timedelta(minutes=30 - minutes),
        "anchored_at": now - timedelta(days=1),
    }
    case.store.execute(
        "CREATE (sem:Entity {uuid: $u, namespace: $ns, group_id: $ns, name: $name}) "
        "CREATE (f:Entity {uuid: $f, structure_role: 'file', structure_project: $project, "
        "structure_path: $path, structure_dirty: true, last_event_op: 'write', "
        f"dirty_at: {_instant(case, 'dirty_at')}}}) "
        f"CREATE (sem)-[:ANCHORED_TO {{created_at: {_instant(case, 'anchored_at')}}}]->(f)",
        params={
            "u": memory, "ns": namespace, "name": case.secret, "f": file_uuid,
            "project": case.project, "path": case.path, **_values(case, times),
        },
    )
    return memory


def _receipt(case: SimpleNamespace, namespace: str) -> str:
    """A memory with a receipt whose notes are the secret."""
    memory = _anchored_memory(case, namespace)
    case.adapter.record_stale_anchor_verification(
        memory_uuid=memory, namespace=namespace, project=case.project, path=case.path,
        outcome="still_valid", notes=case.secret,
        verified_at=datetime.now(UTC).isoformat(),
    )
    return memory


def _probe(
    case: SimpleNamespace, read: Callable[[], Any], marker: str
) -> SimpleNamespace:
    return SimpleNamespace(
        read=read,
        marker=marker,
        fence=case.namespace,
        other_fence=case.other_namespace,
        visible=lambda: case.secret in repr(read()),
    )


def _stale_probe(case: SimpleNamespace) -> SimpleNamespace:
    memory = _anchored_memory(case, case.namespace)
    return _probe(
        case,
        lambda: case.backend.stale_anchored_memories(
            project=case.project, namespace=case.namespace, limit=10
        ),
        memory,
    )


def _list_probe(case: SimpleNamespace) -> SimpleNamespace:
    memory = _receipt(case, case.namespace)
    return _probe(
        case,
        lambda: case.adapter.list_stale_anchor_verifications(
            namespace=case.namespace, memory_uuid=memory, limit=10
        ),
        memory,
    )


def _latest_probe(case: SimpleNamespace) -> SimpleNamespace:
    memory = _receipt(case, case.namespace)
    stale = [{
        "memory_uuid": memory,
        "path": case.path,
        "dirty_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }]
    return _probe(
        case,
        lambda: case.adapter.latest_stale_anchor_verifications(stale_anchors=stale),
        memory,
    )


_READS = [
    pytest.param(build, id=build.__name__.lstrip("_"))
    for build in (_stale_probe, _list_probe, _latest_probe)
]


@pytest.mark.parametrize("build", _READS)
def test_read_shows_text_only_while_no_erase_covers_it(
    case: SimpleNamespace, build: Callable[[SimpleNamespace], SimpleNamespace]
) -> None:
    probe = build(case)
    seen = {"clear": probe.visible()}

    _fence(case, probe.fence)
    seen["fenced"] = probe.visible()
    _set_fence(case, probe.fence, [])

    _mark(case, probe.marker)
    seen["marked"] = probe.visible()
    _unmark(case, probe.marker)

    _fence(case, probe.other_fence)
    seen["other_namespace_fenced"] = probe.visible()
    _set_fence(case, probe.other_fence, [])

    _fence(case, probe.fence)
    _mark(case, probe.marker)
    _set_fence(case, probe.fence, [])
    _unmark(case, probe.marker)
    seen["released"] = probe.visible()

    assert seen == _EXPECTED


@pytest.mark.parametrize("cover", ["marker", "fence"])
def test_a_covered_stale_row_does_not_take_the_page_slot(
    case: SimpleNamespace, cover: str
) -> None:
    covered_namespace = case.other_namespace if cover == "fence" else case.namespace
    covered = _anchored_memory(case, covered_namespace, minutes=20)
    clear = _anchored_memory(case, case.namespace)
    if cover == "marker":
        _mark(case, covered)
    else:
        _fence(case, covered_namespace)

    rows = case.backend.stale_anchored_memories(project=case.project, limit=1)

    assert [row["memory_uuid"] for row in rows] == [clear]


def test_a_covered_receipt_does_not_take_the_page_slot(case: SimpleNamespace) -> None:
    clear = _receipt(case, case.namespace)
    covered = _receipt(case, case.namespace)
    _mark(case, covered)

    rows = case.adapter.list_stale_anchor_verifications(namespace=case.namespace, limit=1)

    assert [row["memory_uuid"] for row in rows] == [clear]
