"""Online tests for the explorer reads on both engines while an erase withholds rows.

A covered node -- one carrying an ``ErasureMarker``, or sitting in a namespace with an active
``EvidenceNamespaceFence`` -- is dropped before any explorer listing can order or page it, so a
covered row never takes a slot a clear row would have had. The uuid-addressed reads keep the
node's identity (``uuid``, ``labels``, ``scope``, ``created_at``) and drop every other column, and
the graph reads drop a covered node together with every edge that pointed at it. Every case runs
against Neo4j and FalkorDB through the shared fixtures, whose ``store`` fixture installs
FalkorDB's indexes.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.verbatim_skip_status import VERBATIM_SKIPPED_SUBSTAGE
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.consolidation import (
    FalkorConsolidationRepository,
)
from menhir.infrastructure.falkor_backend.explorer import FalkorExplorerRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j_backend.explorer import Neo4jExplorerRepository
from menhir.infrastructure.view_repository import ViewRepository
from menhir.services.subject_export import ExportRefused, export_subject_data
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_SEED_NAME = "seed name"
_SEED_CONTENT = "seed content"
_SEED_SUMMARY = "seed summary"
_SEED_SOURCE = "test"
_SEED_ERROR = "seed processing error"
_PROJECTION_ERROR = "projection processing error"
_SEED_USER = "seed user"
_SEED_FRESHNESS = "ACTIVE"
_SEED_SHARPNESS = 0.5
_NEIGHBOUR_NAME = "neighbour name"
_EPI_NAME = "seed episode"
_EPI_CONTENT = "seed episode content"
_SESSION_ENTITY_NAME = "session entity"
_SESSION_EPISODE_NAME = "session episode"
_OLDEST = "1900-01-01T00:00:00+00:00"
_NEWEST = "2999-01-02T00:00:00+00:00"
_LIST_LIMIT = 25
_DETAIL_KEYS = (
    "uuid",
    "name",
    "labels",
    "scope",
    "session_id",
    "user_id",
    "source",
    "user_flagged",
    "freshness",
    "sharpness",
    "emotions",
    "nodes_touched",
    "edges_touched",
    "created_at",
    "last_accessed",
    "content",
    "summary",
    "neighbors",
    "episodes",
)
_WITHHELD_KEPT = ("uuid", "labels", "scope", "created_at")
_SPELLINGS = [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("default", id="default"),
]
_INSTANT = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})")


def _at(offset_seconds: int) -> str:
    baseline = datetime(2020, 1, 1, tzinfo=UTC)
    return (baseline + timedelta(seconds=offset_seconds)).isoformat()


@dataclass(frozen=True)
class _Seed:
    """Handles one seeded read needs: its row uuid, its session and its extra rows."""

    uuid: str
    session_id: str = ""
    extra: str = ""
    members: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Counter Views (list_counters / history) and session entities under erasure
# ---------------------------------------------------------------------------

_COUNTER_SUBJECT = "counter subject"
_COUNTER_NAME = "counter name"
_COUNTER_VALUE = 7.5
_COUNTER_LOW_VALUE = 1.5
_COUNTER_OLD_TS = _at(0)
_COUNTER_NEW_TS = _at(3600)
_WH_ENTITY_NAME = "withheld explorer seed"
_WH_ENTITY_CONTENT = "withheld explorer seed content"
_WH_ENTITY_SUMMARY = "withheld explorer seed summary"
_WH_ENTITY_SHARPNESS = 0.5


def _wh_norm_instant(value: Any) -> str | None:
    if value is None:
        return None
    match = _INSTANT.match(str(value))
    return match.group(1) if match else str(value)


def _wh_assert_row(
    row: dict[str, Any], expected: dict[str, Any], instant_keys: tuple[str, ...] = ()
) -> None:
    assert set(row) == set(expected), (row, expected)
    for key, want in expected.items():
        got = _wh_norm_instant(row[key]) if key in instant_keys else row[key]
        wanted = _wh_norm_instant(want) if key in instant_keys else want
        assert got == wanted, (key, got, wanted)


def _wh_assert_rows(
    rows: list[dict[str, Any]],
    expected: list[dict[str, Any]],
    instant_keys: tuple[str, ...] = (),
) -> None:
    assert len(rows) == len(expected), (rows, expected)
    for row, want in zip(rows, expected, strict=True):
        _wh_assert_row(row, want, instant_keys)


def _wh_counter_view_key(namespace: str | None, subject: str, counter: str) -> str:
    return f"{(namespace or '').strip()}::{subject.strip().lower()}::{counter.strip().lower()}"


def _wh_seed_counter_view(
    case: SimpleNamespace,
    *,
    namespace: str | None,
    subject: str = _COUNTER_SUBJECT,
    counter: str = _COUNTER_NAME,
    value: float = _COUNTER_VALUE,
    valid_at: str = _COUNTER_OLD_TS,
    expired_at: str | None = None,
    current: bool = True,
) -> str:
    """Seed a counter Entity View with every property its queries read.

    It has no neighbours and no episodes; that bare node is the normal seeded counter view.
    """
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "view_kind": "counter",
        "view_subject": subject,
        "qs_counter": counter,
        "view_value": value,
        "view_key": _wh_counter_view_key(namespace, subject, counter),
        "view_current": current,
        "namespace": namespace,
    }
    props, params = _node_props(
        case, values, {"valid_at": valid_at, "expired_at": expired_at}
    )
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def _wh_counter_row(
    value: float = _COUNTER_VALUE, valid_at: str = _COUNTER_OLD_TS
) -> dict[str, Any]:
    return {
        "subject": _COUNTER_SUBJECT,
        "counter": _COUNTER_NAME,
        "value": value,
        "valid_at": valid_at,
    }


def _wh_seed_counter_history(case: SimpleNamespace, namespace: str | None) -> tuple[str, str]:
    old = _wh_seed_counter_view(
        case,
        namespace=namespace,
        value=_COUNTER_LOW_VALUE,
        valid_at=_COUNTER_OLD_TS,
        expired_at=_COUNTER_NEW_TS,
        current=False,
    )
    new = _wh_seed_counter_view(
        case,
        namespace=namespace,
        value=_COUNTER_VALUE,
        valid_at=_COUNTER_NEW_TS,
        current=True,
    )
    return old, new


def _wh_history_rows() -> list[dict[str, Any]]:
    return [
        {
            "value": _COUNTER_VALUE,
            "current": True,
            "valid_at": _COUNTER_NEW_TS,
            "expired_at": None,
        },
        {
            "value": _COUNTER_LOW_VALUE,
            "current": False,
            "valid_at": _COUNTER_OLD_TS,
            "expired_at": _COUNTER_NEW_TS,
        },
    ]


def test_list_counters_returns_the_full_row_when_nothing_covers_it(
    case: SimpleNamespace,
) -> None:
    _wh_seed_counter_view(case, namespace=case.namespace)

    rows = case.views.list_counters()

    assert len(rows) == 1
    _wh_assert_row(rows[0], _wh_counter_row(), ("valid_at",))


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_list_counters_drops_a_covered_row(case: SimpleNamespace, covered_by: str) -> None:
    node_uuid = _wh_seed_counter_view(case, namespace=case.namespace)
    if covered_by == "marker":
        _add_marker(case, node_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert case.views.list_counters() == []


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_list_counters_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    _wh_seed_counter_view(case, namespace=stored)

    assert len(case.views.list_counters()) == 1

    _set_fence(case, "default", _active_ops())

    assert case.views.list_counters() == []


def test_list_counters_page_refills_when_a_covered_row_would_have_filled_it(
    case: SimpleNamespace,
) -> None:
    _wh_seed_counter_view(
        case, namespace=case.other_namespace, value=_COUNTER_VALUE
    )
    _wh_seed_counter_view(case, namespace=case.namespace, value=_COUNTER_LOW_VALUE)

    rows = case.views.list_counters(limit=1)
    assert [row["value"] for row in rows] == [_COUNTER_VALUE]

    _set_fence(case, case.other_namespace, _active_ops())

    rows = case.views.list_counters(limit=1)
    assert [row["value"] for row in rows] == [_COUNTER_LOW_VALUE]


def test_list_counters_is_clear_under_an_idle_fence_with_epoch(
    case: SimpleNamespace,
) -> None:
    _wh_seed_counter_view(case, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=7)

    rows = case.views.list_counters()

    assert len(rows) == 1
    _wh_assert_row(rows[0], _wh_counter_row(), ("valid_at",))


def test_history_returns_the_full_current_and_superseded_rows_when_clear(
    case: SimpleNamespace,
) -> None:
    _wh_seed_counter_history(case, case.namespace)

    rows = case.views.history(
        subject=_COUNTER_SUBJECT, counter=_COUNTER_NAME, namespace=case.namespace
    )

    _wh_assert_rows(rows, _wh_history_rows(), ("valid_at", "expired_at"))


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_history_drops_covered_rows(case: SimpleNamespace, covered_by: str) -> None:
    old_uuid, new_uuid = _wh_seed_counter_history(case, case.namespace)
    if covered_by == "marker":
        _add_marker(case, old_uuid)
        _add_marker(case, new_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    rows = case.views.history(
        subject=_COUNTER_SUBJECT, counter=_COUNTER_NAME, namespace=case.namespace
    )

    assert rows == []


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_history_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    _wh_seed_counter_view(case, namespace=stored)

    rows = case.views.history(
        subject=_COUNTER_SUBJECT, counter=_COUNTER_NAME, namespace=stored
    )
    assert [row["value"] for row in rows] == [_COUNTER_VALUE]

    _set_fence(case, "default", _active_ops())

    assert (
        case.views.history(
            subject=_COUNTER_SUBJECT, counter=_COUNTER_NAME, namespace=stored
        )
        == []
    )


def test_history_is_clear_under_an_idle_fence_with_epoch(case: SimpleNamespace) -> None:
    _wh_seed_counter_view(case, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=7)

    rows = case.views.history(
        subject=_COUNTER_SUBJECT, counter=_COUNTER_NAME, namespace=case.namespace
    )

    assert len(rows) == 1
    _wh_assert_row(
        rows[0],
        {
            "value": _COUNTER_VALUE,
            "current": True,
            "valid_at": _COUNTER_OLD_TS,
            "expired_at": None,
        },
        ("valid_at", "expired_at"),
    )


def _wh_seed_session_entity(case: SimpleNamespace, *, namespace: str | None) -> str:
    """Seed a SESSION Entity for fetch_session_entities.

    It has no neighbours and no episodes. No episode mentions it, so the derived retirement
    rule never retires it -- that bare node is the normal seeded session view.
    """
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _WH_ENTITY_NAME,
        "content": _WH_ENTITY_CONTENT,
        "summary": _WH_ENTITY_SUMMARY,
        "scope": "SESSION",
        "session_id": case.session_id,
        "user_flagged": False,
        "type": "SEMANTIC",
        "sharpness": _WH_ENTITY_SHARPNESS,
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _COUNTER_OLD_TS})
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def _wh_canonical_namespace(namespace: str | None) -> str:
    raw = "" if namespace is None else namespace
    return "default" if raw in ("", "default") else raw


def _wh_session_row(
    case: SimpleNamespace, node_uuid: str, namespace: str | None
) -> dict[str, Any]:
    return {
        "uuid": node_uuid,
        "name": _WH_ENTITY_NAME,
        "content": _WH_ENTITY_CONTENT,
        "summary": _WH_ENTITY_SUMMARY,
        "type": "SEMANTIC",
        "sharpness": _WH_ENTITY_SHARPNESS,
        "user_flagged": False,
        "session_id": case.session_id,
        "namespace": _wh_canonical_namespace(namespace),
        "created_at": _COUNTER_OLD_TS,
        "ttl_expires": None,
    }


def test_fetch_session_entities_returns_the_full_row_when_nothing_covers_it(
    case: SimpleNamespace,
) -> None:
    node_uuid = _wh_seed_session_entity(case, namespace=case.namespace)

    rows = case.consolidation.fetch_session_entities(
        session_id=case.session_id, leave_out_erasing=True
    )

    assert len(rows) == 1
    _wh_assert_row(
        rows[0], _wh_session_row(case, node_uuid, case.namespace), ("created_at",)
    )


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_fetch_session_entities_leaves_out_a_covered_row(
    case: SimpleNamespace, covered_by: str
) -> None:
    node_uuid = _wh_seed_session_entity(case, namespace=case.namespace)
    if covered_by == "marker":
        _add_marker(case, node_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert (
        case.consolidation.fetch_session_entities(
            session_id=case.session_id, leave_out_erasing=True
        )
        == []
    )


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_fetch_session_entities_default_still_returns_a_covered_row(
    case: SimpleNamespace, covered_by: str
) -> None:
    node_uuid = _wh_seed_session_entity(case, namespace=case.namespace)
    if covered_by == "marker":
        _add_marker(case, node_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    rows = case.consolidation.fetch_session_entities(session_id=case.session_id)

    assert [row["uuid"] for row in rows] == [node_uuid]
    _wh_assert_row(
        rows[0], _wh_session_row(case, node_uuid, case.namespace), ("created_at",)
    )


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_fetch_session_entities_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    node_uuid = _wh_seed_session_entity(case, namespace=stored)

    rows = case.consolidation.fetch_session_entities(
        session_id=case.session_id, leave_out_erasing=True
    )
    assert [row["uuid"] for row in rows] == [node_uuid]

    _set_fence(case, "default", _active_ops())

    assert (
        case.consolidation.fetch_session_entities(
            session_id=case.session_id, leave_out_erasing=True
        )
        == []
    )


def test_fetch_session_entities_is_clear_under_an_idle_fence_with_epoch(
    case: SimpleNamespace,
) -> None:
    node_uuid = _wh_seed_session_entity(case, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=7)

    rows = case.consolidation.fetch_session_entities(
        session_id=case.session_id, leave_out_erasing=True
    )

    assert [row["uuid"] for row in rows] == [node_uuid]
    _wh_assert_row(
        rows[0], _wh_session_row(case, node_uuid, case.namespace), ("created_at",)
    )


# ---------------------------------------------------------------------------
# Backend fence read and subject export on both engines
# ---------------------------------------------------------------------------


def _wh_telemetry_sidecar(tmp_path: Path) -> Path:
    """A private telemetry DB under tmp_path, never the default telemetry database."""
    db_path = tmp_path / "telemetry.db"
    ErasureSubjectStore(db_path).ensure_ready()
    return db_path


def _wh_fence_state(rows: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    for row in rows:
        if row.get("namespace_key") == key:
            return row
    return None


def _wh_seed_export_entity(case: SimpleNamespace, *, namespace: str) -> str:
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": "export seed",
        "content": "export seed content",
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {})
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def test_erasure_fence_states_reports_an_active_fence(case: SimpleNamespace) -> None:
    _set_fence(case, case.namespace, _active_ops())

    row = _wh_fence_state(case.backend.erasure_fence_states(), case.namespace)

    assert row is not None
    assert row["namespace_key"] == case.namespace
    assert row["erasing"] is True


def test_erasure_fence_states_reports_an_idle_fence_with_its_epoch(
    case: SimpleNamespace,
) -> None:
    _set_idle_fence(case, case.namespace, epoch=5)

    row = _wh_fence_state(case.backend.erasure_fence_states(), case.namespace)

    assert row == {
        "namespace_key": case.namespace,
        "erasure_epoch": 5,
        "erasing": False,
    }


def test_export_refuses_while_a_fence_is_active_and_leaves_no_output(
    case: SimpleNamespace, tmp_path: Path
) -> None:
    _set_fence(case, case.namespace, _active_ops())
    out = tmp_path / "bundle"
    db_path = _wh_telemetry_sidecar(tmp_path)

    with pytest.raises(ExportRefused, match="erase is in progress"):
        export_subject_data(
            case.store,
            output_dir=out,
            telemetry_db_path=db_path,
            namespace=case.namespace,
        )

    assert not out.exists(), "a refused export left an output directory behind"


def test_export_succeeds_with_an_idle_fence_with_epoch(
    case: SimpleNamespace, tmp_path: Path
) -> None:
    node_uuid = _wh_seed_export_entity(case, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=3)
    out = tmp_path / "bundle"
    db_path = _wh_telemetry_sidecar(tmp_path)

    manifest = export_subject_data(
        case.store,
        output_dir=out,
        telemetry_db_path=db_path,
        namespace=case.namespace,
    )

    assert (out / "manifest.json").exists()
    assert manifest["graph_nodes"] == 1
    assert manifest["withheld_node_uuids"] == 0
    assert node_uuid in (out / "graph_nodes.jsonl").read_text(encoding="utf-8")


def test_export_filter_on_a_different_namespace_succeeds_while_a_fence_is_active(
    case: SimpleNamespace, tmp_path: Path
) -> None:
    covered_uuid = _wh_seed_export_entity(case, namespace=case.namespace)
    other_uuid = _wh_seed_export_entity(case, namespace=case.other_namespace)
    _set_fence(case, case.namespace, _active_ops())
    out = tmp_path / "bundle"
    db_path = _wh_telemetry_sidecar(tmp_path)

    manifest = export_subject_data(
        case.store,
        output_dir=out,
        telemetry_db_path=db_path,
        namespace=case.other_namespace,
    )

    nodes_text = (out / "graph_nodes.jsonl").read_text(encoding="utf-8")
    assert manifest["graph_nodes"] == 1
    assert manifest["coverage"]["namespace_filter"] == case.other_namespace
    assert other_uuid in nodes_text
    assert covered_uuid not in nodes_text


@pytest.fixture
def case(engine: str, store: Any) -> Iterator[SimpleNamespace]:
    base = uuid4().hex[:12]
    case = SimpleNamespace(
        engine=engine,
        store=store,
        repo=_explorer_repo(engine, store),
        views=ViewRepository(store),
        consolidation=_consolidation_repo(engine, store),
        backend=build_graph_backend(store),
        native=engine == "falkor",
        namespace=f"wh-{base}",
        other_namespace=f"wx-{base}",
        session_id=f"sess-{base}",
        uuids=[],
        marker_subjects=[],
        fences={},
    )
    try:
        yield case
    finally:
        _cleanup(case)


def _explorer_repo(engine_name: str, store: Any) -> Any:
    if engine_name == "neo4j":
        return Neo4jExplorerRepository(store)
    return FalkorExplorerRepository(store)


def _consolidation_repo(engine_name: str, store: Any) -> Any:
    if engine_name == "neo4j":
        return ConsolidationRepository(store)
    return FalkorConsolidationRepository(store)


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


def _remember_fence(case: SimpleNamespace, key: str) -> None:
    if key in case.fences:
        return
    existing = case.store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "RETURN f.erasing_ops AS ops",
        params={"key": key},
    )
    case.fences[key] = list(existing[0].get("ops") or []) if existing else None


def _set_fence(case: SimpleNamespace, key: str, erasing_ops: list[str]) -> None:
    _remember_fence(case, key)
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "SET f.erasing_ops = $ops",
        params={"key": key, "ops": list(erasing_ops)},
    )


def _set_idle_fence(case: SimpleNamespace, key: str, epoch: int = 3) -> None:
    """A released fence: no erase in flight, but the silo has been erased before."""
    _remember_fence(case, key)
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $key}) "
        "SET f.erasing_ops = [], f.erasure_epoch = $epoch",
        params={"key": key, "epoch": epoch},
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


def _stamp(
    case: SimpleNamespace, param: str, iso: str
) -> tuple[str, dict[str, Any]]:
    """The Cypher expression and params storing *iso* in this engine's own instant form."""
    if case.native:
        return f"${param}", {param: encode_instant(datetime.fromisoformat(iso))}
    return f"datetime(${param})", {param: iso}


def _node_props(
    case: SimpleNamespace, values: dict[str, Any], instants: dict[str, str | None]
) -> tuple[str, dict[str, Any]]:
    """The ``key: $key, ...`` property fragment and params for a seeded node's props.

    ``None`` values are left out of the node entirely, so a missing property can be seeded.
    """
    fragments: list[str] = []
    params: dict[str, Any] = {}
    for key, value in values.items():
        if value is None:
            continue
        fragments.append(f"{key}: ${key}")
        params[key] = value
    for key, iso in instants.items():
        if iso is None:
            continue
        expression, stamp_params = _stamp(case, key, iso)
        fragments.append(f"{key}: {expression}")
        params.update(stamp_params)
    return ", ".join(fragments), params


def _seed_episode(
    case: SimpleNamespace,
    *,
    namespace: str | None,
    created_at: str,
    state: str = "READY",
    attempts: int | None = None,
    stage: str | None = None,
    progress: float | None = None,
    steps_total: int | None = None,
    steps_completed: int | None = None,
    tasks_attempt: int | None = None,
    tasks_total: int | None = None,
    last_task_at: str | None = None,
    heartbeat_at: str | None = None,
    completed_at: str | None = None,
    error: str | None = None,
    substage: str | None = None,
    skipped_for: str | None = None,
) -> str:
    """An Episodic row carrying the processing columns the explorer lists project."""
    epi_uuid = _new_uuid(case)
    values = {
        "uuid": epi_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "source": _SEED_SOURCE,
        "session_id": case.session_id,
        "processing_state": state,
        "processing_attempts": attempts,
        "processing_stage": stage,
        "processing_progress": progress,
        "processing_steps_total": steps_total,
        "processing_steps_completed": steps_completed,
        "processing_llm_tasks_attempt": tasks_attempt,
        "processing_llm_tasks_total": tasks_total,
        "processing_error": error,
        "processing_substage": substage,
        "extraction_skipped_for": skipped_for,
        "namespace": namespace,
    }
    instants = {
        "created_at": created_at,
        "processing_completed_at": completed_at,
        "processing_llm_last_task_at": last_task_at,
        "processing_heartbeat_at": heartbeat_at,
    }
    props, params = _node_props(case, values, instants)
    case.store.execute(f"CREATE (:Episodic {{{props}}})", params=params)
    return epi_uuid


def _seed_bare_entity(case: SimpleNamespace, *, namespace: str | None) -> str:
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "summary": _SEED_SUMMARY,
        "scope": "PERSISTENT",
        "freshness": _SEED_FRESHNESS,
        "type": "TEMPORAL",
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _at(0)})
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def _seed_neighbour(
    case: SimpleNamespace, node_uuid: str, *, namespace: str | None
) -> tuple[str, str]:
    """A linked Entity neighbour of *node_uuid*: the neighbour's and the edge's uuids."""
    neighbor_uuid = _new_uuid(case)
    rel_uuid = _new_uuid(case)
    values = {
        "uuid": neighbor_uuid,
        "name": _NEIGHBOUR_NAME,
        "scope": "PERSISTENT",
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _at(4200)})
    case.store.execute(
        f"MATCH (n:Entity {{uuid: $node_uuid}}) "
        f"CREATE (m:Entity {{{props}}}) "
        "CREATE (n)-[:RELATES_TO {uuid: $rel_uuid}]->(m)",
        params={"node_uuid": node_uuid, "rel_uuid": rel_uuid, **params},
    )
    return neighbor_uuid, rel_uuid


def _seed_mentioning_episode(
    case: SimpleNamespace, node_uuid: str, *, namespace: str | None
) -> str:
    epi_uuid = _new_uuid(case)
    values = {
        "uuid": epi_uuid,
        "name": _EPI_NAME,
        "content": _EPI_CONTENT,
        "source": _SEED_SOURCE,
        "scope": "SESSION",
        "session_id": case.session_id,
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _at(3600)})
    case.store.execute(
        f"MATCH (n:Entity {{uuid: $node_uuid}}) "
        f"CREATE (epi:Episodic {{{props}}}) "
        "CREATE (epi)-[:MENTIONS]->(n)",
        params={"node_uuid": node_uuid, **params},
    )
    return epi_uuid


def _seed_detail_node(case: SimpleNamespace, *, namespace: str | None) -> _Seed:
    """A fully populated Entity with an Entity neighbour and a mentioning episode."""
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "summary": _SEED_SUMMARY,
        "scope": "PERSISTENT",
        "freshness": _SEED_FRESHNESS,
        "sharpness": _SEED_SHARPNESS,
        "session_id": case.session_id,
        "user_id": _SEED_USER,
        "source": _SEED_SOURCE,
        "type": "TEMPORAL",
        "namespace": namespace,
    }
    props, params = _node_props(
        case, values, {"created_at": _at(0), "last_accessed": _at(3000)}
    )
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    neighbor_uuid, _rel_uuid = _seed_neighbour(case, node_uuid, namespace=namespace)
    episode_uuid = _seed_mentioning_episode(case, node_uuid, namespace=namespace)
    return _Seed(
        uuid=node_uuid,
        session_id=case.session_id,
        extra=episode_uuid,
        members=(neighbor_uuid, episode_uuid),
    )


def _seed_flagged_entity(case: SimpleNamespace, *, namespace: str | None) -> str:
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "scope": "SESSION",
        "session_id": case.session_id,
        "user_flagged": True,
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _at(0)})
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def _seed_candidate(case: SimpleNamespace, *, namespace: str | None) -> str:
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "source": _SEED_SOURCE,
        "scope": "CANDIDATE",
        "session_id": case.session_id,
        "candidate_cluster_id": "cluster-seed",
        "candidate_kind": "fact",
        "candidate_type": "semantic",
        "candidate_label": "label-seed",
        "candidate_evidence_strength": 0.75,
        "candidate_distinct_sessions": 3,
        "candidate_notes": "notes-seed",
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": _at(0)})
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    return node_uuid


def _seed_search_entity(
    case: SimpleNamespace,
    *,
    namespace: str | None,
    summary: str,
    created_at: str,
    connected: bool,
) -> str:
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": _SEED_NAME,
        "summary": summary,
        "scope": "PERSISTENT",
        "session_id": case.session_id,
        "source": _SEED_SOURCE,
        "namespace": namespace,
    }
    props, params = _node_props(
        case, values, {"created_at": created_at, "last_accessed": _at(3000)}
    )
    case.store.execute(f"CREATE (:Entity {{{props}}})", params=params)
    if connected:
        _seed_neighbour(case, node_uuid, namespace=namespace)
    return node_uuid


def _seed_session_node(
    case: SimpleNamespace,
    *,
    label: str,
    namespace: str | None,
    created_at: str,
    name: str = _SEED_NAME,
) -> str:
    """A node stamped with the case's session, carrying the explorer session columns."""
    node_uuid = _new_uuid(case)
    values = {
        "uuid": node_uuid,
        "name": name,
        "scope": "SESSION",
        "session_id": case.session_id,
        "source": _SEED_SOURCE,
        "namespace": namespace,
    }
    props, params = _node_props(case, values, {"created_at": created_at})
    case.store.execute(f"CREATE (:{label} {{{props}}})", params=params)
    return node_uuid


def _link(case: SimpleNamespace, source_uuid: str, target_uuid: str) -> str:
    rel_uuid = _new_uuid(case)
    case.store.execute(
        "MATCH (a {uuid: $source}), (b {uuid: $target}) "
        "CREATE (a)-[:RELATES_TO {uuid: $rel}]->(b)",
        params={"source": source_uuid, "target": target_uuid, "rel": rel_uuid},
    )
    return rel_uuid


def _seed_verbatim_client(
    case: SimpleNamespace, *, namespace: str | None
) -> _Seed:
    """A verbatim-skipped client whose ENRICHING evidence projection carries an error."""
    client_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=_at(0),
        state="READY",
        substage=VERBATIM_SKIPPED_SUBSTAGE,
    )
    projection_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=_at(4200),
        state="ENRICHING",
        error=_PROJECTION_ERROR,
    )
    case.store.execute(
        "MATCH (c:Episodic {uuid: $client}) SET c.extraction_skipped_for = $projection",
        params={"client": client_uuid, "projection": projection_uuid},
    )
    return _Seed(
        uuid=client_uuid,
        session_id=case.session_id,
        extra=projection_uuid,
        members=(client_uuid, projection_uuid),
    )


# --------------------------------------------------------------------------- comparison helpers
def _norm_instant(value: Any) -> str | None:
    """The minute-precision prefix of a stored instant, however the engine renders it."""
    if value is None:
        return None
    match = _INSTANT.match(str(value))
    return match.group(1) if match else str(value)


def _assert_full_row(
    row: dict[str, Any], expected: dict[str, Any], instants: tuple[str, ...]
) -> None:
    """Every column of *row* equals *expected*, with instants compared at minute precision."""
    assert set(row) == set(expected), sorted(set(row) ^ set(expected))
    for key, value in expected.items():
        if key in instants:
            assert _norm_instant(row[key]) == _norm_instant(value), (key, row[key], value)
        else:
            assert row[key] == value, (key, row[key], value)


def _row_for(rows: list[dict[str, Any]], uuid: str) -> dict[str, Any] | None:
    for row in rows:
        if row.get("uuid") == uuid:
            return row
    return None


def _graph_nodes(elements: dict[str, list[dict[str, Any]]]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            str(node["data"]["id"]),
            node["data"]["label"],
            node["data"]["scope"],
            node["classes"],
        )
        for node in elements["nodes"]
    )


def _graph_edge_ids(elements: dict[str, list[dict[str, Any]]]) -> set[str]:
    return {str(edge["data"]["id"]) for edge in elements["edges"]}


def _session_node_rows(detail: dict[str, Any]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            str(node["uuid"]),
            node["name"],
            tuple(node["labels"]),
            node["scope"],
            node["source"],
        )
        for node in detail["nodes"]
    )


# --------------------------------------------------------------------------- list reads
@dataclass(frozen=True)
class _ListRead:
    """One explorer list read, its seed and the full row a clear read returns for that seed."""

    seed: Callable[..., _Seed]
    fetch: Callable[[SimpleNamespace, int], list[dict[str, Any]]]
    instants: tuple[str, ...]
    expected: Callable[[SimpleNamespace, _Seed], dict[str, Any]]


def _seed_recent(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    created = _NEWEST if sorts_first else _at(0)
    epi_uuid = _seed_episode(
        case, namespace=namespace, created_at=created, state="READY", attempts=0
    )
    return _Seed(uuid=epi_uuid, session_id=case.session_id)


def _expected_recent(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "created_at": _at(0),
        "preview": _SEED_CONTENT,
        "nodes_touched": 0,
        "edges_touched": 0,
    }


def _seed_queued(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    created = _OLDEST if sorts_first else _at(0)
    epi_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=created,
        state="PENDING",
        attempts=1,
        stage="queued",
        progress=0.5,
        steps_total=4,
        steps_completed=1,
        tasks_attempt=1,
        tasks_total=2,
        last_task_at=_at(600),
        heartbeat_at=_at(1200),
    )
    return _Seed(uuid=epi_uuid, session_id=case.session_id)


def _expected_queued(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "processing_state": "PENDING",
        "processing_stage": "queued",
        "processing_progress": 0.5,
        "processing_steps_total": 4,
        "processing_steps_completed": 1,
        "processing_llm_tasks_attempt": 1,
        "processing_llm_tasks_total": 2,
        "processing_llm_last_task_at": _at(600),
        "processing_attempts": 1,
        "queued_at": _at(0),
        "processing_heartbeat_at": _at(1200),
        "processing_error": None,
        "preview": _SEED_CONTENT,
    }


def _seed_failed(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    stamp = _NEWEST if sorts_first else _at(1800)
    epi_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=stamp,
        state="FAILED",
        attempts=2,
        completed_at=stamp,
        error=_SEED_ERROR,
    )
    return _Seed(uuid=epi_uuid, session_id=case.session_id)


def _expected_failed(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "processing_state": "FAILED",
        "processing_attempts": 2,
        "failed_at": _at(1800),
        "processing_error": _SEED_ERROR,
        "preview": _SEED_CONTENT,
    }


def _seed_recovered(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    completed = _NEWEST if sorts_first else _at(2400)
    epi_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=_at(0),
        state="READY",
        attempts=2,
        stage="ready",
        progress=100.0,
        completed_at=completed,
    )
    return _Seed(uuid=epi_uuid, session_id=case.session_id)


def _expected_recovered(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "processing_state": "READY",
        "processing_stage": "ready",
        "processing_progress": 100.0,
        "processing_attempts": 2,
        "recovered_at": _at(2400),
        "preview": _SEED_CONTENT,
    }


def _seed_successful(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    completed = _NEWEST if sorts_first else _at(2400)
    epi_uuid = _seed_episode(
        case,
        namespace=namespace,
        created_at=_at(0),
        state="READY",
        attempts=1,
        stage="ready",
        progress=100.0,
        completed_at=completed,
    )
    return _Seed(uuid=epi_uuid, session_id=case.session_id)


def _expected_successful(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "processing_state": "READY",
        "processing_stage": "ready",
        "processing_progress": 100.0,
        "processing_attempts": 1,
        "completed_at": _at(2400),
        "preview": _SEED_CONTENT,
    }


def _seed_flagged(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    node_uuid = _seed_flagged_entity(case, namespace=namespace)
    if sorts_first:
        _set_created_at(case, node_uuid, _NEWEST)
    return _Seed(uuid=node_uuid, session_id=case.session_id)


def _expected_flagged(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "labels": ["Entity"],
        "scope": "SESSION",
        "session_id": seed.session_id,
    }


def _seed_candidate_read(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    node_uuid = _seed_candidate(case, namespace=namespace)
    if sorts_first:
        _set_created_at(case, node_uuid, _NEWEST)
    return _Seed(uuid=node_uuid, session_id=case.session_id)


def _set_created_at(case: SimpleNamespace, node_uuid: str, iso: str) -> None:
    """Move a seeded node's ``created_at`` so it sorts first in a descending page."""
    expression, params = _stamp(case, "stamp", iso)
    case.store.execute(
        f"MATCH (n:Entity {{uuid: $uuid}}) SET n.created_at = {expression}",
        params={"uuid": node_uuid, **params},
    )


def _expected_candidate(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "candidate_revision": None,
        "name": _SEED_NAME,
        "content": _SEED_CONTENT,
        "source": _SEED_SOURCE,
        "cluster_id": "cluster-seed",
        "kind": "fact",
        "type": "semantic",
        "label": "label-seed",
        "evidence_strength": 0.75,
        "distinct_sessions": 3,
        "first_seen": None,
        "last_seen": None,
        "notes": "notes-seed",
        "created_at": _at(0),
    }


def _search_summary(case: SimpleNamespace) -> str:
    return f"{_SEED_SUMMARY} {case.namespace}"


def _seed_search(
    case: SimpleNamespace, namespace: str | None, *, sorts_first: bool
) -> _Seed:
    node_uuid = _seed_search_entity(
        case,
        namespace=namespace,
        summary=_search_summary(case),
        created_at=_NEWEST if sorts_first else _at(0),
        connected=sorts_first,
    )
    return _Seed(uuid=node_uuid, session_id=case.session_id)


def _expected_search(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "scope": "PERSISTENT",
        "session_id": seed.session_id,
        "source": _SEED_SOURCE,
        "user_flagged": False,
        "last_accessed": _at(3000),
        "connection_count": 0,
        "summary_preview": _search_summary(case),
    }


_LIST_READS: dict[str, _ListRead] = {
    "recent_episodes": _ListRead(
        seed=_seed_recent,
        fetch=lambda case, limit: case.repo.recent_episodes(limit=limit),
        instants=("created_at",),
        expected=_expected_recent,
    ),
    "queued_episodes": _ListRead(
        seed=_seed_queued,
        fetch=lambda case, limit: case.repo.queued_episodes(limit=limit),
        instants=("queued_at", "processing_llm_last_task_at", "processing_heartbeat_at"),
        expected=_expected_queued,
    ),
    "failed_episodes": _ListRead(
        seed=_seed_failed,
        fetch=lambda case, limit: case.repo.failed_episodes(limit=limit),
        instants=("failed_at",),
        expected=_expected_failed,
    ),
    "recovered_episodes": _ListRead(
        seed=_seed_recovered,
        fetch=lambda case, limit: case.repo.recovered_episodes(limit=limit),
        instants=("recovered_at",),
        expected=_expected_recovered,
    ),
    "successful_episodes": _ListRead(
        seed=_seed_successful,
        fetch=lambda case, limit: case.repo.successful_episodes(limit=limit),
        instants=("completed_at",),
        expected=_expected_successful,
    ),
    "flagged_nodes": _ListRead(
        seed=_seed_flagged,
        fetch=lambda case, limit: case.repo.flagged_nodes(limit=limit),
        instants=(),
        expected=_expected_flagged,
    ),
    "candidates": _ListRead(
        seed=_seed_candidate_read,
        fetch=lambda case, limit: case.repo.candidates(limit=limit),
        instants=("created_at",),
        expected=_expected_candidate,
    ),
    "search_entities": _ListRead(
        seed=_seed_search,
        fetch=lambda case, limit: case.repo.search_entities(case.namespace, limit=limit),
        instants=("last_accessed",),
        expected=_expected_search,
    ),
}


@pytest.mark.parametrize("read", sorted(_LIST_READS))
def test_list_read_returns_the_full_expected_row_when_nothing_covers_it(
    case: SimpleNamespace, read: str
) -> None:
    spec = _LIST_READS[read]
    seed = spec.seed(case, case.namespace, sorts_first=False)

    rows = spec.fetch(case, _LIST_LIMIT)

    assert [row["uuid"] for row in rows] == [seed.uuid]
    _assert_full_row(rows[0], spec.expected(case, seed), spec.instants)


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
@pytest.mark.parametrize("read", sorted(_LIST_READS))
def test_list_read_drops_a_row_the_erase_covers(
    case: SimpleNamespace, read: str, covered_by: str
) -> None:
    spec = _LIST_READS[read]
    seed = spec.seed(case, case.namespace, sorts_first=False)
    if covered_by == "marker":
        _add_marker(case, seed.uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert spec.fetch(case, _LIST_LIMIT) == []


@pytest.mark.parametrize("read", sorted(_LIST_READS))
def test_list_read_leaves_a_row_visible_under_an_idle_fence(
    case: SimpleNamespace, read: str
) -> None:
    spec = _LIST_READS[read]
    seed = spec.seed(case, case.namespace, sorts_first=False)
    _set_idle_fence(case, case.namespace)

    rows = spec.fetch(case, _LIST_LIMIT)

    assert [row["uuid"] for row in rows] == [seed.uuid]
    _assert_full_row(rows[0], spec.expected(case, seed), spec.instants)


@pytest.mark.parametrize("stored", _SPELLINGS)
@pytest.mark.parametrize("read", sorted(_LIST_READS))
def test_list_read_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, read: str, stored: str | None
) -> None:
    spec = _LIST_READS[read]
    seed = spec.seed(case, stored, sorts_first=False)

    assert [row["uuid"] for row in spec.fetch(case, _LIST_LIMIT)] == [seed.uuid]

    _set_fence(case, "default", _active_ops())

    assert spec.fetch(case, _LIST_LIMIT) == []


@pytest.mark.parametrize("read", sorted(_LIST_READS))
def test_list_read_page_refills_when_the_covered_row_would_have_filled_it(
    case: SimpleNamespace, read: str
) -> None:
    spec = _LIST_READS[read]
    covered = spec.seed(case, case.other_namespace, sorts_first=True)
    visible = spec.seed(case, case.namespace, sorts_first=False)

    assert [row["uuid"] for row in spec.fetch(case, 1)] == [covered.uuid]

    _set_fence(case, case.other_namespace, _active_ops())

    assert [row["uuid"] for row in spec.fetch(case, 1)] == [visible.uuid]


# --------------------------------------------------------------------------- queued skip projection
def test_queued_episodes_shows_a_clear_projection_error(case: SimpleNamespace) -> None:
    seed = _seed_verbatim_client(case, namespace=case.namespace)

    rows = case.repo.queued_episodes(limit=_LIST_LIMIT)
    client = _row_for(rows, seed.uuid)

    assert client is not None
    assert client["processing_state"] == "ENRICHING"
    assert client["processing_error"] == _PROJECTION_ERROR


def test_queued_episodes_clears_a_marked_projection_error_but_keeps_the_client_row(
    case: SimpleNamespace,
) -> None:
    seed = _seed_verbatim_client(case, namespace=case.namespace)
    _add_marker(case, seed.extra)

    rows = case.repo.queued_episodes(limit=_LIST_LIMIT)
    client = _row_for(rows, seed.uuid)

    assert client is not None
    assert client["processing_state"] == "ENRICHING"
    assert client["processing_error"] is None
    assert _row_for(rows, seed.extra) is None


# --------------------------------------------------------------------------- node detail
def _expected_detail(case: SimpleNamespace, seed: _Seed) -> dict[str, Any]:
    return {
        "uuid": seed.uuid,
        "name": _SEED_NAME,
        "labels": ["Entity"],
        "scope": "PERSISTENT",
        "session_id": case.session_id,
        "user_id": _SEED_USER,
        "source": _SEED_SOURCE,
        "user_flagged": False,
        "freshness": _SEED_FRESHNESS,
        "sharpness": _SEED_SHARPNESS,
        "emotions": None,
        "nodes_touched": None,
        "edges_touched": None,
        "created_at": _at(0),
        "last_accessed": _at(3000),
        "content": _SEED_CONTENT,
        "summary": _SEED_SUMMARY,
    }


def _neighbor_rows(entries: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            str(entry["uuid"]),
            entry["name"],
            tuple(entry["labels"]),
            entry["scope"],
            entry["rel_type"],
        )
        for entry in entries
    )


def _episode_rows(entries: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            str(entry["uuid"]),
            entry["name"],
            tuple(entry["labels"]),
            entry["session_id"],
            _norm_instant(entry["created_at"]),
        )
        for entry in entries
    )


def test_a_neighbour_without_a_uuid_does_not_break_the_detail_or_graph(
    case: SimpleNamespace,
) -> None:
    """A turn is keyed by ``turn_id`` and may have no uuid, so its marker lookup compares null."""
    seed = _seed_detail_node(case, namespace=case.namespace)
    _neighbor_uuid, episode_uuid = seed.members
    case.store.execute(
        "MATCH (e:Episodic {uuid: $uuid}) "
        "CREATE (e)-[:ADMITTED_ON]->(:TurnEvidence {turn_id: $turn, namespace: $ns})",
        params={"uuid": episode_uuid, "turn": f"turn-{episode_uuid}", "ns": case.namespace},
    )

    detail = case.repo.node_detail(episode_uuid)
    elements = case.repo.graph_elements(episode_uuid, 1)

    assert detail is not None
    assert [entry["uuid"] for entry in detail["neighbors"]] == [seed.uuid]
    assert {node["data"]["id"] for node in elements["nodes"]} >= {episode_uuid, seed.uuid}


def test_node_detail_returns_every_column_and_its_relations_when_clear(
    case: SimpleNamespace,
) -> None:
    seed = _seed_detail_node(case, namespace=case.namespace)
    neighbor_uuid, episode_uuid = seed.members

    detail = case.repo.node_detail(seed.uuid)

    assert detail is not None
    assert "withheld" not in detail
    base = dict(detail)
    neighbors = base.pop("neighbors")
    episodes = base.pop("episodes")
    _assert_full_row(base, _expected_detail(case, seed), ("created_at", "last_accessed"))
    assert _neighbor_rows(neighbors) == sorted(
        [
            (neighbor_uuid, _NEIGHBOUR_NAME, ("Entity",), "PERSISTENT", "RELATES_TO"),
            (episode_uuid, _EPI_NAME, ("Episodic",), "SESSION", "MENTIONS"),
        ]
    )
    assert _episode_rows(episodes) == sorted(
        [(episode_uuid, _EPI_NAME, ("Episodic",), case.session_id, _norm_instant(_at(3600)))]
    )


@pytest.mark.parametrize(
    ("covered_by", "reason"),
    [("marker", "erased"), ("fence", "erase_in_progress")],
)
def test_node_detail_withholds_every_column_but_the_node_identity(
    case: SimpleNamespace, covered_by: str, reason: str
) -> None:
    seed = _seed_detail_node(case, namespace=case.namespace)
    if covered_by == "marker":
        _add_marker(case, seed.uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    detail = case.repo.node_detail(seed.uuid)

    assert detail is not None
    assert detail["withheld"] == reason
    assert detail["uuid"] == seed.uuid
    assert detail["labels"] == ["Entity"]
    assert detail["scope"] == "PERSISTENT"
    assert _norm_instant(detail["created_at"]) == _norm_instant(_at(0))
    assert detail["neighbors"] == []
    assert detail["episodes"] == []
    assert set(detail) == set(_DETAIL_KEYS) | {"withheld"}
    for key in set(_DETAIL_KEYS) - set(_WITHHELD_KEPT) - {"neighbors", "episodes"}:
        assert detail[key] is None, key


def test_node_detail_of_an_isolated_node_has_no_relations(
    case: SimpleNamespace,
) -> None:
    node_uuid = _seed_bare_entity(case, namespace=case.namespace)

    detail = case.repo.node_detail(node_uuid)

    assert detail is not None
    assert "withheld" not in detail
    assert detail["name"] == _SEED_NAME
    assert detail["neighbors"] == []
    assert detail["episodes"] == []


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_node_detail_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    node_uuid = _seed_bare_entity(case, namespace=stored)

    clear = case.repo.node_detail(node_uuid)
    assert clear is not None
    assert "withheld" not in clear

    _set_fence(case, "default", _active_ops())

    covered = case.repo.node_detail(node_uuid)
    assert covered is not None
    assert covered["withheld"] == "erase_in_progress"
    for key in set(_DETAIL_KEYS) - set(_WITHHELD_KEPT) - {"neighbors", "episodes"}:
        assert covered[key] is None, key


def test_node_detail_is_clear_under_an_idle_fence(case: SimpleNamespace) -> None:
    seed = _seed_detail_node(case, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=7)

    detail = case.repo.node_detail(seed.uuid)

    assert detail is not None
    assert "withheld" not in detail
    assert detail["name"] == _SEED_NAME
    assert detail["content"] == _SEED_CONTENT
    assert len(detail["neighbors"]) == 2
    assert len(detail["episodes"]) == 1


# --------------------------------------------------------------------------- graph reads
@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_graph_elements_of_a_covered_seed_are_empty(
    case: SimpleNamespace, covered_by: str
) -> None:
    seed = _seed_bare_entity(case, namespace=case.namespace)
    _seed_neighbour(case, seed, namespace=case.namespace)
    if covered_by == "marker":
        _add_marker(case, seed)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert case.repo.graph_elements(seed, 1) == {"nodes": [], "edges": []}


def test_graph_elements_of_an_isolated_node_hold_only_the_node(
    case: SimpleNamespace,
) -> None:
    seed = _seed_bare_entity(case, namespace=case.namespace)

    elements = case.repo.graph_elements(seed, 1)

    assert elements == {
        "nodes": [
            {
                "data": {"id": seed, "label": _SEED_NAME, "scope": "PERSISTENT"},
                "classes": "entity persistent",
            }
        ],
        "edges": [],
    }


def test_graph_elements_keep_a_clear_seed_its_neighbour_and_its_edge(
    case: SimpleNamespace,
) -> None:
    seed = _seed_bare_entity(case, namespace=case.namespace)
    neighbor_uuid, rel_uuid = _seed_neighbour(case, seed, namespace=case.namespace)

    elements = case.repo.graph_elements(seed, 1)

    assert _graph_nodes(elements) == sorted(
        [
            (seed, _SEED_NAME, "PERSISTENT", "entity persistent"),
            (neighbor_uuid, _NEIGHBOUR_NAME, "PERSISTENT", "entity persistent"),
        ]
    )
    assert elements["edges"] == [
        {
            "data": {
                "id": rel_uuid,
                "source": seed,
                "target": neighbor_uuid,
                "label": "RELATES_TO",
                "scope": "unknown",
            }
        }
    ]


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_graph_elements_drop_a_covered_neighbour_and_its_edge(
    case: SimpleNamespace, covered_by: str
) -> None:
    seed = _seed_bare_entity(case, namespace=case.namespace)
    neighbor_uuid, _rel_uuid = _seed_neighbour(
        case, seed, namespace=case.other_namespace
    )
    if covered_by == "marker":
        _add_marker(case, neighbor_uuid)
    else:
        _set_fence(case, case.other_namespace, _active_ops())

    elements = case.repo.graph_elements(seed, 1)

    assert _graph_nodes(elements) == [
        (seed, _SEED_NAME, "PERSISTENT", "entity persistent")
    ]
    assert elements["edges"] == []


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_graph_elements_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    seed = _seed_bare_entity(case, namespace=stored)

    assert _graph_nodes(case.repo.graph_elements(seed, 1)) == [
        (seed, _SEED_NAME, "PERSISTENT", "entity persistent")
    ]

    _set_fence(case, "default", _active_ops())

    assert case.repo.graph_elements(seed, 1) == {"nodes": [], "edges": []}


def test_graph_elements_are_clear_under_an_idle_fence(case: SimpleNamespace) -> None:
    seed = _seed_bare_entity(case, namespace=case.namespace)
    neighbor_uuid, rel_uuid = _seed_neighbour(case, seed, namespace=case.namespace)
    _set_idle_fence(case, case.namespace, epoch=7)

    elements = case.repo.graph_elements(seed, 1)

    assert [uuid for uuid, *_rest in _graph_nodes(elements)] == sorted(
        [seed, neighbor_uuid]
    )
    assert _graph_edge_ids(elements) == {rel_uuid}


def test_session_graph_elements_keep_clear_nodes_and_their_edge(
    case: SimpleNamespace,
) -> None:
    entity_uuid = _seed_session_node(
        case,
        label="Entity",
        namespace=case.namespace,
        created_at=_at(0),
        name=_SESSION_ENTITY_NAME,
    )
    episode_uuid = _seed_session_node(
        case,
        label="Episodic",
        namespace=case.namespace,
        created_at=_at(60),
        name=_SESSION_EPISODE_NAME,
    )
    rel_uuid = _link(case, entity_uuid, episode_uuid)

    elements = case.repo.session_graph_elements(case.session_id)

    assert _graph_nodes(elements) == sorted(
        [
            (
                entity_uuid,
                _SESSION_ENTITY_NAME,
                "SESSION",
                "entity session",
            ),
            (
                episode_uuid,
                _SESSION_EPISODE_NAME,
                "SESSION",
                "episode session",
            ),
        ]
    )
    assert _graph_edge_ids(elements) == {rel_uuid}


def test_session_graph_elements_drop_a_marked_node_and_its_edge(
    case: SimpleNamespace,
) -> None:
    entity_uuid = _seed_session_node(
        case,
        label="Entity",
        namespace=case.namespace,
        created_at=_at(0),
        name=_SESSION_ENTITY_NAME,
    )
    episode_uuid = _seed_session_node(
        case,
        label="Episodic",
        namespace=case.namespace,
        created_at=_at(60),
        name=_SESSION_EPISODE_NAME,
    )
    _link(case, entity_uuid, episode_uuid)
    _add_marker(case, episode_uuid)

    elements = case.repo.session_graph_elements(case.session_id)

    assert _graph_nodes(elements) == [
        (entity_uuid, _SESSION_ENTITY_NAME, "SESSION", "entity session")
    ]
    assert elements["edges"] == []


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_session_graph_elements_are_empty_when_every_node_is_covered(
    case: SimpleNamespace, covered_by: str
) -> None:
    entity_uuid = _seed_session_node(
        case, label="Entity", namespace=case.namespace, created_at=_at(0)
    )
    episode_uuid = _seed_session_node(
        case, label="Episodic", namespace=case.namespace, created_at=_at(60)
    )
    _link(case, entity_uuid, episode_uuid)
    if covered_by == "marker":
        _add_marker(case, entity_uuid)
        _add_marker(case, episode_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert case.repo.session_graph_elements(case.session_id) == {
        "nodes": [],
        "edges": [],
    }


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_session_graph_elements_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    node_uuid = _seed_session_node(
        case, label="Entity", namespace=stored, created_at=_at(0)
    )

    assert [uuid for uuid, *_rest in _graph_nodes(
        case.repo.session_graph_elements(case.session_id)
    )] == [node_uuid]

    _set_fence(case, "default", _active_ops())

    assert case.repo.session_graph_elements(case.session_id) == {
        "nodes": [],
        "edges": [],
    }


def test_session_graph_elements_are_clear_under_an_idle_fence(
    case: SimpleNamespace,
) -> None:
    node_uuid = _seed_session_node(
        case, label="Entity", namespace=case.namespace, created_at=_at(0)
    )
    _set_idle_fence(case, case.namespace, epoch=7)

    elements = case.repo.session_graph_elements(case.session_id)

    assert [uuid for uuid, *_rest in _graph_nodes(elements)] == [node_uuid]


# --------------------------------------------------------------------------- session detail
def test_session_detail_counts_every_clear_node_with_its_columns(
    case: SimpleNamespace,
) -> None:
    entity_uuid = _seed_session_node(
        case,
        label="Entity",
        namespace=case.namespace,
        created_at=_at(0),
        name=_SESSION_ENTITY_NAME,
    )
    episode_uuid = _seed_session_node(
        case,
        label="Episodic",
        namespace=case.namespace,
        created_at=_at(60),
        name=_SESSION_EPISODE_NAME,
    )

    detail = case.repo.session_detail(case.session_id)

    assert detail is not None
    assert detail["session_id"] == case.session_id
    assert detail["node_count"] == 2
    assert detail["episode_count"] == 1
    assert _session_node_rows(detail) == sorted(
        [
            (
                entity_uuid,
                _SESSION_ENTITY_NAME,
                ("Entity",),
                "SESSION",
                _SEED_SOURCE,
            ),
            (
                episode_uuid,
                _SESSION_EPISODE_NAME,
                ("Episodic",),
                "SESSION",
                _SEED_SOURCE,
            ),
        ]
    )


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_session_detail_drops_a_covered_node_from_its_counts_and_list(
    case: SimpleNamespace, covered_by: str
) -> None:
    entity_uuid = _seed_session_node(
        case,
        label="Entity",
        namespace=case.other_namespace,
        created_at=_at(0),
        name=_SESSION_ENTITY_NAME,
    )
    episode_uuid = _seed_session_node(
        case,
        label="Episodic",
        namespace=case.namespace,
        created_at=_at(60),
        name=_SESSION_EPISODE_NAME,
    )
    if covered_by == "marker":
        _add_marker(case, episode_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    detail = case.repo.session_detail(case.session_id)

    assert detail is not None
    assert detail["node_count"] == 1
    assert detail["episode_count"] == 0
    assert _session_node_rows(detail) == [
        (entity_uuid, _SESSION_ENTITY_NAME, ("Entity",), "SESSION", _SEED_SOURCE)
    ]


@pytest.mark.parametrize("covered_by", ["fence", "marker"])
def test_session_detail_is_none_when_every_node_is_covered(
    case: SimpleNamespace, covered_by: str
) -> None:
    node_uuid = _seed_session_node(
        case, label="Entity", namespace=case.namespace, created_at=_at(0)
    )
    if covered_by == "marker":
        _add_marker(case, node_uuid)
    else:
        _set_fence(case, case.namespace, _active_ops())

    assert case.repo.session_detail(case.session_id) is None


@pytest.mark.parametrize("stored", _SPELLINGS)
def test_session_detail_under_a_default_fence_covers_every_stored_spelling(
    case: SimpleNamespace, stored: str | None
) -> None:
    node_uuid = _seed_session_node(
        case, label="Entity", namespace=stored, created_at=_at(0)
    )

    clear = case.repo.session_detail(case.session_id)

    assert clear is not None
    assert clear["node_count"] == 1
    assert [node["uuid"] for node in clear["nodes"]] == [node_uuid]

    _set_fence(case, "default", _active_ops())

    assert case.repo.session_detail(case.session_id) is None


def test_session_detail_is_clear_under_an_idle_fence(case: SimpleNamespace) -> None:
    entity_uuid = _seed_session_node(
        case, label="Entity", namespace=case.namespace, created_at=_at(0)
    )
    _set_idle_fence(case, case.namespace, epoch=7)

    detail = case.repo.session_detail(case.session_id)

    assert detail is not None
    assert detail["node_count"] == 1
    assert [node["uuid"] for node in detail["nodes"]] == [entity_uuid]
