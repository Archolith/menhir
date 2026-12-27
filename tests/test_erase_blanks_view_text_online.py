"""Online erasure blanking of every dependent View version on both engines (#901, ADR 0028 step 4).

Every erase path keeps the View node and its identity but empties its text/value, drops every
unlisted property (including an extension kind's own property), and preserves the retire stamp.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.view_erase_blank import (
    SCALAR_VIEW_KINDS,
    blanked_property_names,
)
from menhir.infrastructure.view_models import ViewKind
from menhir.infrastructure.view_projection_repair import COMPLETE
from menhir.infrastructure.view_repository import ViewRepository

pytestmark = pytest.mark.online

ENGINES = ("neo4j", "falkor")
PATHS = ("memory", "namespace", "purge")
_VALID_1 = "2020-01-01T00:00:00+00:00"
_VALID_2 = "2020-01-02T00:00:00+00:00"
_RETIRED_REASON = {
    "memory": "contributing_evidence_erased",
    "namespace": "contributing_namespace_erased",
    "purge": "contributing_evidence_erased",
}


class _ExtensionKind(ViewKind):
    """A non-built-in kind that writes its own property no keep-list names."""

    name = "extension_probe"
    read_fields = "n.uuid AS uuid, n.view_subject AS subject"

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return str(payload["slot"])

    def signature(self, payload: dict[str, Any]) -> str:
        return str(payload["value"])

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        return f"{subject} extension", str(payload["value"])

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"view_value": str(payload["value"]), "extension_note": str(payload["value"])}

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"uuid": row.get("uuid"), "subject": row.get("subject")}


_EXTENSION = _ExtensionKind()
ALL_KINDS = tuple(sorted([*ViewRepository.KINDS, _EXTENSION.name]))
_KIND_IDS = [f"kind-{name}" for name in ALL_KINDS]
_ANCHOR_EDGES = (
    ("scalar_state", "CURRENT_ANCHOR"),
    ("scalar_state", "CONTRIBUTED_TO"),
    ("scalar_history", "HISTORY_ENTRY"),
)
_ANCHOR_IDS = [f"{kind}-{edge}" for kind, edge in _ANCHOR_EDGES]
_REFRESH_MODES = ("plain", "refresh", "replace")


@pytest.fixture(params=ENGINES)
def engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def store(engine: str, request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if engine == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from tests._falkor_indexes import build_installed_indexes

    repo = FalkorLiteRepository(tmp_path / "erase-blank.rdb")
    try:
        build_installed_indexes(repo)
        yield repo
    finally:
        repo.close()


@pytest.fixture
def views(store: Any) -> Iterator[ViewRepository]:
    original = dict(ViewRepository.KINDS)
    try:
        yield ViewRepository(store, kinds={**original, _EXTENSION.name: _EXTENSION})
    finally:
        ViewRepository.KINDS.clear()
        ViewRepository.KINDS.update(original)


@pytest.fixture
def case(
    engine: str,
    store: Any,
    views: ViewRepository,
    request: pytest.FixtureRequest,
) -> SimpleNamespace:
    base = uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"erase-blank:{request.node.nodeid}")
    h = base.hex
    return SimpleNamespace(
        engine=engine,
        store=store,
        views=views,
        adapter=MemoryGraphAdapter(store),
        base=h,
        erased_ns=f"er-{h[:10]}",
        view_ns=f"vw-{h[10:20]}",
        keep_ns=f"kp-{h[20:30]}",
        erased_turn=f"gone-{h[:12]}",
        live_turn=f"live-{h[12:24]}",
        subject_uuid=str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"erase-blank-subject:{h}")),
        sentinel=f"sentinel{h[:12]}",
    )


def _epoch(case: SimpleNamespace, namespace: str) -> int:
    return int(case.adapter.read_gate_fence(namespace).epoch)


def _node_props(case: SimpleNamespace, node_uuid: str) -> dict[str, Any] | None:
    rows = case.store.execute(
        "MATCH (n) WHERE n.uuid = $u RETURN properties(n) AS p", params={"u": node_uuid}
    )
    return dict(rows[0]["p"]) if rows else None


def _contains(value: Any, needle: str) -> bool:
    if isinstance(value, str):
        return needle in value
    if isinstance(value, dict):
        return any(_contains(k, needle) or _contains(v, needle) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains(v, needle) for v in value)
    return False


def _all_props(case: SimpleNamespace) -> list[dict[str, Any]]:
    rows = list(case.store.execute("MATCH (n) RETURN properties(n) AS p"))
    rows += list(case.store.execute("MATCH (a)-[r]->(b) RETURN properties(r) AS p"))
    return [dict(row["p"]) for row in rows if row.get("p") is not None]


def _assert_no_sentinel(case: SimpleNamespace, needle: str) -> None:
    for props in _all_props(case):
        assert not _contains(props, needle), props

def _create_turn(
    case: SimpleNamespace,
    namespace: str,
    turn_id: str,
    *,
    text: str,
    finalized: bool = False,
    generation: int = 0,
) -> None:
    case.store.execute(
        "CREATE (:TurnEvidence {turn_id: $t, namespace: $ns, role: 'user', declarant: 'user', "
        "text: $x, evidence_finalized: $f, evidence_generation: $g})",
        params={"t": turn_id, "ns": namespace, "x": text, "f": bool(finalized), "g": int(generation)},
    )


def _create_subject_entity(case: SimpleNamespace, namespace: str, name: str = "my coins") -> None:
    case.store.execute(
        "CREATE (:Entity {uuid: $u, name: $n, group_id: $ns, namespace: $ns})",
        params={"u": case.subject_uuid, "n": name, "ns": namespace},
    )


def _seed_version(
    case: SimpleNamespace, kind_name: str, *, sentinel: str, version: int
) -> dict[str, Any]:
    views, ns, epoch = case.views, case.view_ns, _epoch(case, case.view_ns)
    subject = f"{sentinel} subject"
    valid = _VALID_1 if version == 1 else _VALID_2
    if kind_name == "counter":
        return views.record_counter(
            subject=subject, counter=f"{sentinel} counter", value=float(version),
            valid_at=valid, namespace=ns, read_epoch=epoch,
        )
    if kind_name == "timeline":
        entries = [
            {"when": valid, "what": f"{sentinel} event {i}"}
            for i in range(1, version + 1)
        ]
        return views.record_timeline(
            subject=subject, entries=entries, namespace=ns, read_epoch=epoch
        )
    if kind_name == "admission_audit":
        return views.record(
            "admission_audit", subject=subject, namespace=ns, read_epoch=epoch,
            requested_source=f"{sentinel} requested", effective_source=f"{sentinel} effective",
            granted=version == 1, reason=f"{sentinel} reason {version}",
            verdict_id=f"{sentinel}-verdict-{version}", valid_at=valid,
        )
    if kind_name == "scalar_state":
        return views.record_scalar_state(
            subject=subject, subject_uuid=case.subject_uuid, attribute="owned", scope="",
            value_kind="status", unit="", value=f"{sentinel} value {version}",
            valid_at=valid, namespace=ns, read_epoch=epoch,
        )
    if kind_name == "scalar_history":
        return views.record_scalar_history(
            subject=subject, subject_uuid=case.subject_uuid, attribute="owned", scope="",
            value_kind="status", unit="",
            entries=[{
                "assertion_id": f"{sentinel}-assert-{version}", "operation": "absolute",
                "value": f"{sentinel} value {version}", "valid_at": valid, "episode_uuid": "",
            }],
            history_signature=f"{sentinel}-sig-{version}", operation_counts={"absolute": 1},
            entry_count=1, first_valid_at=valid, last_valid_at=valid,
            namespace=ns, read_epoch=epoch,
        )
    return views.record(
        kind_name, subject=subject, namespace=ns, read_epoch=epoch,
        slot=f"{sentinel} slot", value=f"{sentinel} value {version}", valid_at=valid,
    )


def _seed_two_versions(
    case: SimpleNamespace, kind_name: str, sentinel: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    first = _seed_version(case, kind_name, sentinel=sentinel, version=1)
    second = _seed_version(case, kind_name, sentinel=sentinel, version=2)
    first_props = _node_props(case, first["uuid"]) or {}
    second_props = _node_props(case, second["uuid"]) or {}
    assert first_props.get("view_current") is False
    assert second_props.get("view_current") is True
    assert _contains(first_props, sentinel) and _contains(second_props, sentinel)
    return first, second


def _attach_to_erased_turn(
    case: SimpleNamespace, view_uuids: list[str], turn_id: str
) -> None:
    for view_uuid in view_uuids:
        case.store.execute(
            "MATCH (v:Entity {uuid: $v}), (e:TurnEvidence {turn_id: $e}) "
            "SET v.episode_uuids = $eps, v.supporting_event_count = 1 "
            "MERGE (e)-[:MENTIONS]->(v)",
            params={"v": view_uuid, "e": turn_id, "eps": [turn_id]},
        )


def _link_anchor(
    case: SimpleNamespace,
    view_uuid: str,
    assertion_id: str,
    edge: str,
    *,
    ordinal: int | None = None,
) -> None:
    props = "" if ordinal is None else " {ordinal: $o}"
    params: dict[str, Any] = {"v": view_uuid, "a": assertion_id}
    if ordinal is not None:
        params["o"] = ordinal
    query = (
        "MATCH (v:Entity {uuid: $v}), (a:TypedAssertion {assertion_id: $a}) "
        f"MERGE (v)-[:{edge}{props}]->(a)"
    )
    case.store.execute(query, params=params)


def _record_assertion(
    case: SimpleNamespace,
    *,
    namespace: str,
    anchor: str,
    value: int,
    valid_at: str,
    stated_span: str,
) -> dict[str, Any]:
    assertion = TypedAssertion(
        subject_uuid=case.subject_uuid, subject_display="my coins",
        attribute="owned", scope="", value_kind="count", unit="",
        operation="absolute", value=value, stated_span=stated_span,
        episode_uuid=anchor, valid_at=valid_at, learned_at=valid_at,
        evidence_tier="user", perceiver_version="v1", namespace=namespace,
    )
    recorded = case.adapter.record_typed_assertion(
        assertion, read_epoch=_epoch(case, namespace)
    )
    assert recorded["binding_pending"] is False
    return recorded


def _erase(case: SimpleNamespace, path: str) -> None:
    if path == "memory":
        result = case.adapter.delete_memory_detailed(
            case.erased_turn, scope_namespace=case.erased_ns
        )
        assert result["touched"] is True
    elif path == "namespace":
        case.adapter.delete_namespace(case.erased_ns, namespace=case.erased_ns)
    else:
        assert case.adapter.purge_turn_evidence(case.erased_ns) >= 1


def _receipt_for(case: SimpleNamespace, view_uuid: str) -> dict[str, Any] | None:
    rows = case.store.execute(
        "MATCH (r:ViewProjectionRepair {view_uuid: $v}) RETURN properties(r) AS p",
        params={"v": view_uuid},
    )
    assert len(rows) <= 1, rows
    return dict(rows[0]["p"]) if rows else None


def _assert_blank(
    case: SimpleNamespace,
    view_uuid: str,
    kind_name: str,
    original_key: str,
    *,
    current_before: bool,
    path: str,
) -> None:
    props = _node_props(case, view_uuid)
    assert props is not None, view_uuid
    assert props.get("is_view") is True
    assert props.get("view_kind") == kind_name
    assert props.get("view_current") is False
    assert props.get("qs_current") is False
    for field in ("name", "summary", "content"):
        assert props.get(field) == "", (field, props.get(field))
    assert set(props) <= set(blanked_property_names()), set(props) - set(blanked_property_names())
    if kind_name in SCALAR_VIEW_KINDS:
        assert props.get("view_key") == original_key
    else:
        assert props.get("view_key") is None
    if current_before:
        assert props.get("retired") is True
        assert props.get("retired_reason") == _RETIRED_REASON[path]


@pytest.mark.parametrize("kind_name", ALL_KINDS, ids=_KIND_IDS)
@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_no_sentinel_survives_any_erase_path_for_any_view_kind(
    case: SimpleNamespace, kind_name: str, path: str
) -> None:
    _create_turn(case, case.erased_ns, case.erased_turn, text=case.sentinel)
    first, second = _seed_two_versions(case, kind_name, case.sentinel)
    _attach_to_erased_turn(case, [first["uuid"], second["uuid"]], case.erased_turn)

    _erase(case, path)

    _assert_no_sentinel(case, case.sentinel)
    receipt = _receipt_for(case, second["uuid"])
    assert receipt is not None
    if kind_name in SCALAR_VIEW_KINDS:
        assert receipt.get("view_key") == second["view_key"]
    else:
        for field in ("view_key", "predicate", "domain"):
            assert receipt.get(field) is None


@pytest.mark.parametrize("kind_name", ALL_KINDS, ids=_KIND_IDS)
@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_blanked_versions_keep_identity_and_stay_views(
    case: SimpleNamespace, kind_name: str, path: str
) -> None:
    _create_turn(case, case.erased_ns, case.erased_turn, text=case.sentinel)
    first, second = _seed_two_versions(case, kind_name, case.sentinel)
    _attach_to_erased_turn(case, [first["uuid"], second["uuid"]], case.erased_turn)

    _erase(case, path)

    _assert_blank(
        case, first["uuid"], kind_name, first["view_key"],
        current_before=False, path=path,
    )
    _assert_blank(
        case, second["uuid"], kind_name, second["view_key"],
        current_before=True, path=path,
    )


@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_a_view_sharing_no_evidence_with_the_erased_item_keeps_its_text(
    case: SimpleNamespace, path: str
) -> None:
    _create_turn(case, case.erased_ns, case.erased_turn, text=case.sentinel)
    keep_sentinel = f"keep{case.base[12:24]}"
    result = case.views.record_counter(
        subject=f"{keep_sentinel} subject", counter="widgets", value=7.0,
        valid_at=_VALID_1, namespace=case.keep_ns, read_epoch=_epoch(case, case.keep_ns),
    )
    before = _node_props(case, result["uuid"]) or {}

    _erase(case, path)

    after = _node_props(case, result["uuid"]) or {}
    assert after.get("view_current") is True
    for field in ("name", "summary", "content"):
        assert after.get(field) == before.get(field)
    assert keep_sentinel in str(after.get("name"))


@pytest.mark.parametrize(("kind_name", "edge"), _ANCHOR_EDGES, ids=_ANCHOR_IDS)
@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_an_anchor_edge_alone_is_enough_to_blank_a_scalar_view(
    case: SimpleNamespace, kind_name: str, edge: str, path: str
) -> None:
    _create_subject_entity(case, case.view_ns)
    _create_turn(
        case, case.erased_ns, case.erased_turn, text=case.sentinel,
        finalized=True, generation=0,
    )
    assertion = _record_assertion(
        case, namespace=case.erased_ns, anchor=case.erased_turn, value=37,
        valid_at=_VALID_1, stated_span=f"{case.sentinel} I own 37 coins",
    )
    view = _seed_version(case, kind_name, sentinel=case.sentinel, version=1)
    _link_anchor(
        case, view["uuid"], assertion["assertion_id"], edge,
        ordinal=0 if edge == "HISTORY_ENTRY" else None,
    )
    before = _node_props(case, view["uuid"]) or {}
    assert case.erased_turn not in (before.get("episode_uuids") or [])
    assert before.get("turn_evidence_uuid") != case.erased_turn

    _erase(case, path)

    _assert_no_sentinel(case, case.sentinel)
    _assert_blank(
        case, view["uuid"], kind_name, view["view_key"],
        current_before=True, path=path,
    )


@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_an_event_edge_alone_is_enough_to_blank_a_timeline(
    case: SimpleNamespace, path: str
) -> None:
    _create_turn(case, case.erased_ns, case.erased_turn, text=case.sentinel)
    view = _seed_version(case, "timeline", sentinel=case.sentinel, version=1)
    case.store.execute(
        "MATCH (v:Entity {uuid: $v}) "
        "CREATE (e:TypedEventAssertion {assertion_id: $a, namespace: $ns, group_id: $ns, "
        "episode_uuid: $t, turn_evidence_uuid: $t, what: $x}) "
        "CREATE (v)-[:EVENT_HISTORY_ENTRY {ordinal: 0}]->(e)",
        params={"v": view["uuid"], "a": f"event-{case.base[:12]}", "ns": case.erased_ns,
                "t": case.erased_turn, "x": case.sentinel},
    )

    _erase(case, path)

    _assert_no_sentinel(case, case.sentinel)
    _assert_blank(
        case, view["uuid"], "timeline", view["view_key"], current_before=True, path=path,
    )


@pytest.mark.parametrize("path", PATHS, ids=PATHS)
def test_a_scalar_view_is_rebuilt_from_its_surviving_evidence(
    case: SimpleNamespace, path: str
) -> None:
    _create_subject_entity(case, case.view_ns)
    _create_turn(case, case.view_ns, case.live_turn, text="live", finalized=True, generation=0)
    _create_turn(
        case, case.erased_ns, case.erased_turn, text=case.sentinel,
        finalized=True, generation=0,
    )
    surviving = _record_assertion(
        case, namespace=case.view_ns, anchor=case.live_turn, value=137,
        valid_at="2020-01-03T00:00:00+00:00", stated_span="I own 137 coins",
    )
    erased = _record_assertion(
        case, namespace=case.erased_ns, anchor=case.erased_turn, value=740,
        valid_at="2020-01-04T00:00:00+00:00",
        stated_span=f"{case.sentinel} I own 740 coins",
    )
    view = case.views.record_scalar_state(
        subject="my coins", subject_uuid=case.subject_uuid, attribute="owned", scope="",
        value_kind="count", unit="", value=740, valid_at="2020-01-04T00:00:00+00:00",
        namespace=case.view_ns, read_epoch=_epoch(case, case.view_ns),
    )
    _link_anchor(case, view["uuid"], erased["assertion_id"], "CURRENT_ANCHOR")
    _link_anchor(case, view["uuid"], surviving["assertion_id"], "CONTRIBUTED_TO")

    _erase(case, path)

    _assert_blank(
        case, view["uuid"], "scalar_state", view["view_key"],
        current_before=True, path=path,
    )
    summary = case.adapter.run_view_projection_repairs(
        [case.erased_ns], owner_id=f"owner-{case.base[:8]}"
    )
    assert summary.get("failed") == 0, summary
    repaired = _receipt_for(case, view["uuid"])
    assert repaired is not None and repaired.get("status") == COMPLETE, repaired
    current = case.store.execute(
        "MATCH (n:Entity {view_kind: 'scalar_state', view_subject_uuid: $u}) "
        "WHERE coalesce(n.view_current, false) AND n.namespace = $ns "
        "RETURN properties(n) AS p",
        params={"u": case.subject_uuid, "ns": case.view_ns},
    )
    assert len(current) == 1
    props = dict(current[0]["p"])
    text = " ".join(str(props.get(k) or "") for k in ("name", "content", "view_name"))
    assert "137" in text and "740" not in text


def test_falkor_turn_purge_retry_after_a_crash_leaves_no_sentinel(
    case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    if case.engine != "falkor":
        pytest.skip("path D is FalkorDB only")
    _create_turn(case, case.erased_ns, case.erased_turn, text=case.sentinel)
    view_uuids = []
    for kind_name in ("counter", "scalar_state", _EXTENSION.name):
        view_uuids.append(
            _seed_version(case, kind_name, sentinel=case.sentinel, version=1)["uuid"]
        )
    _attach_to_erased_turn(case, view_uuids, case.erased_turn)

    original = case.store.execute
    fired = [False]

    def wrapped(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        rows = original(query, params, **kwargs)
        if not fired[0] and "WHERE id(v) = $vid" in query:
            fired[0] = True
            raise RuntimeError("crash after the first per-View write")
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "execute", wrapped)
        with pytest.raises(RuntimeError, match="crash after the first per-View write"):
            case.adapter.purge_turn_evidence(case.erased_ns)

    assert fired[0]
    assert any(_contains(props, case.sentinel) for props in _all_props(case))
    case.adapter.purge_turn_evidence(case.erased_ns)
    _assert_no_sentinel(case, case.sentinel)

@pytest.mark.parametrize("mode", _REFRESH_MODES, ids=_REFRESH_MODES)
def test_a_late_refresh_in_another_namespace_writes_no_text_back(
    case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    sentinel = case.sentinel
    _create_turn(case, case.erased_ns, case.erased_turn, text=sentinel)
    if mode == "replace":
        kind_name = "scalar_state"
        view = case.views.record_scalar_state(
            subject=f"{sentinel} subject", subject_uuid=case.subject_uuid,
            attribute="owned", scope="", value_kind="status", unit="", value=sentinel,
            valid_at=_VALID_1, namespace=case.view_ns,
            read_epoch=_epoch(case, case.view_ns),
        )
    else:
        kind_name = "counter"
        view = case.views.record(
            "counter", subject=f"{sentinel} subject", counter=f"{sentinel} counter",
            value=1.0, valid_at=_VALID_1, namespace=case.view_ns,
            read_epoch=_epoch(case, case.view_ns),
        )
    _attach_to_erased_turn(case, [view["uuid"]], case.erased_turn)
    if mode == "refresh":
        _create_turn(
            case, case.view_ns, case.live_turn, text="live evidence",
            finalized=True, generation=0,
        )
    epoch_b = _epoch(case, case.view_ns)
    original = case.store.execute
    armed = [True]

    def wrapped(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        rows = original(query, params, **kwargs)
        if armed[0] and " AS sig" in query:
            armed[0] = False
            case.adapter.delete_memory_detailed(
                case.erased_turn, scope_namespace=case.erased_ns
            )
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "execute", wrapped)
        with pytest.raises((CopyFenced, ValueError)):
            if mode == "plain":
                case.views.record(
                    "counter", subject=f"{sentinel} subject", counter=f"{sentinel} counter",
                    value=1.0, valid_at=_VALID_1, namespace=case.view_ns,
                    read_epoch=epoch_b,
                    refresh_props={"content": f"{sentinel} late", "summary": f"{sentinel} late"},
                )
            elif mode == "refresh":
                case.views.record(
                    "counter", subject=f"{sentinel} subject", counter=f"{sentinel} counter",
                    value=1.0, valid_at=_VALID_1, namespace=case.view_ns,
                    read_epoch=epoch_b, episode_uuids=[case.live_turn],
                )
            else:
                case.views.record_scalar_state(
                    subject=f"{sentinel} subject", subject_uuid=case.subject_uuid,
                    attribute="owned", scope="", value_kind="status", unit="", value=sentinel,
                    valid_at=_VALID_1, namespace=case.view_ns, read_epoch=epoch_b,
                )

    assert not armed[0], "the late writer never read the current View"
    _assert_blank(
        case, view["uuid"], kind_name, view["view_key"],
        current_before=True, path="memory",
    )
    _assert_no_sentinel(case, sentinel)
