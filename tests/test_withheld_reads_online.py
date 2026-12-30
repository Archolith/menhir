"""Online tests for reads that leave rows out while an erase covers them, on both engines.

A covered node carries an ``ErasureMarker`` or sits in a namespace with an active
``EvidenceNamespaceFence``. The counter reads and the session-entity read drop it before they
order or page, so a covered row never takes a slot a clear row would have had, and the subject
export refuses while a fence is active. Every case runs against Neo4j and FalkorDB through the
shared fixtures, whose ``store`` fixture installs FalkorDB's indexes.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.consolidation import (
    FalkorConsolidationRepository,
)
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.view_repository import ViewRepository
from menhir.services.subject_export import ExportRefused, export_subject_data
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online

_SPELLINGS = [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("default", id="default"),
]
_INSTANT = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})")


def _at(offset_seconds: int) -> str:
    baseline = datetime(2020, 1, 1, tzinfo=UTC)
    return (baseline + timedelta(seconds=offset_seconds)).isoformat()


# ---------------------------------------------------------------------------
# Counter Views (list_counters / history) and session entities under erasure
# ---------------------------------------------------------------------------

_COUNTER_SUBJECT = "counter subject"
_COUNTER_NAME = "counter name"
_COUNTER_VALUE = 7.5
_COUNTER_LOW_VALUE = 1.5
_COUNTER_OLD_TS = _at(0)
_COUNTER_NEW_TS = _at(3600)
_WH_ENTITY_NAME = "withheld seed"
_WH_ENTITY_CONTENT = "withheld seed content"
_WH_ENTITY_SUMMARY = "withheld seed summary"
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
