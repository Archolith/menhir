"""Online tests: no read returns covered text, and promotion cannot make it recallable.

An erase covers a node while an ``ErasureMarker`` names it or its namespace's
``EvidenceNamespaceFence`` holds an erasing operation. A fence on another namespace covers
nothing, and once the marker is gone and the operations are empty the node is visible again.
Every case runs against Neo4j and FalkorDB through the shared fixtures.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.structured_candidate import StructuredCandidate, StructuredRow
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.domain.recall import ScalarAuthorityVerdict
from menhir.domain.retrieval_tuning import CandidateSource
from menhir.infrastructure.withheld_memory import fetch_readable_ids
from menhir.services.recall_erase_recheck import drop_erased_since_read
from menhir.services.recall_pipeline_core import _asof_candidate_uuid, _expiry_candidate_uuid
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
        namespace=f"eip-{base}",
        other_namespace=f"eix-{base}",
        far_namespace=f"eif-{base}",
        subject_namespace=f"eis-{base}",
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
        "MATCH (n) WHERE n.uuid IN $ids OR n.test_id IN $ids "
        "OR n.assertion_id IN $ids OR n.turn_id IN $ids "
        "OR n.view_subject_uuid IN $ids DETACH DELETE n",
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


# --------------------------------------------------------------------------- erase cover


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


# --------------------------------------------------------------------------- seeding


def _new_uuid(case: SimpleNamespace) -> str:
    node_uuid = str(uuid4())
    case.uuids.append(node_uuid)
    return node_uuid


def _create(
    case: SimpleNamespace, label: str, values: dict[str, Any], *, instants: tuple[str, ...] = ()
) -> None:
    """Create one node; ``instants`` names properties set to now in this engine's own form."""
    now = datetime.now(UTC)
    params = dict(values)
    fragments = [f"{key}: ${key}" for key in values]
    for key in instants:
        params[key] = encode_instant(now) if case.native else now.isoformat()
        fragments.append(f"{key}: ${key}" if case.native else f"{key}: datetime(${key})")
    case.store.execute(f"CREATE (:{label} {{{', '.join(fragments)}}})", params=params)


def _link(case: SimpleNamespace, source: str, edge: str, target: str) -> None:
    case.store.execute(
        f"MATCH (a), (b) WHERE coalesce(a.uuid, a.test_id) = $a "
        f"AND coalesce(b.uuid, b.test_id) = $b CREATE (a)-[:{edge}]->(b)",
        params={"a": source, "b": target},
    )


def _entity(case: SimpleNamespace, namespace: str, **props: Any) -> str:
    node_uuid = _new_uuid(case)
    _create(
        case,
        "Entity",
        {"uuid": node_uuid, "namespace": namespace, "group_id": namespace, **props},
        instants=("created_at",),
    )
    return node_uuid


def _todo(case: SimpleNamespace, content: str) -> str:
    node_uuid = _new_uuid(case)
    _create(
        case,
        "Todo",
        {
            "uuid": node_uuid,
            "content": content,
            "status": "open",
            "priority": "normal",
            "namespace": case.namespace,
        },
        instants=("created_at",),
    )
    return node_uuid


def _artifact(case: SimpleNamespace, namespace: str, title: str) -> str:
    """A :WorkArtifact keyed on ``artifact_uuid`` only, as the repository writes it."""
    artifact_uuid = _new_uuid(case)
    _create(
        case,
        "WorkArtifact",
        {
            "test_id": artifact_uuid,
            "artifact_uuid": artifact_uuid,
            "artifact_type": "implementation_plan",
            "title": title,
            "status": "draft",
            "namespace": namespace,
        },
        instants=("created_at", "updated_at"),
    )
    return artifact_uuid


@dataclass
class Probe:
    """One read, whether the secret shows in it, and what an erase of its row would cover."""

    read: Callable[[], Any]
    marker: str
    fence: str
    other_fence: str
    visible: Callable[[], bool]


def _probe(
    case: SimpleNamespace,
    read: Callable[[], Any],
    marker: str,
    *,
    fence: str | None = None,
    other_fence: str | None = None,
) -> Probe:
    return Probe(
        read=read,
        marker=marker,
        fence=fence or case.namespace,
        other_fence=other_fence or case.other_namespace,
        visible=lambda: case.secret in repr(read()),
    )


# --------------------------------------------------------------------------- todo reads


def _list_todos(case: SimpleNamespace) -> Probe:
    node = _todo(case, case.secret)
    todos = case.backend.todos()
    return _probe(case, lambda: todos.list_todos(namespace=case.namespace), node)


def _get_todo(case: SimpleNamespace) -> Probe:
    node = _todo(case, case.secret)
    todos = case.backend.todos()
    return _probe(case, lambda: todos.get_todo(node, namespace=case.namespace), node)


def _search_by_query(case: SimpleNamespace) -> Probe:
    node = _todo(case, f"fix {case.secret}")
    todos = case.backend.todos()
    return _probe(
        case, lambda: todos.search_by_query(case.secret, limit=5, namespace=case.namespace), node
    )


def _search_context_todos(case: SimpleNamespace) -> Probe:
    node = _todo(case, f"fix {case.secret}")
    todos = case.backend.todos()
    return _probe(
        case,
        lambda: todos.search_context_todos(case.secret, limit=5, namespace=case.namespace),
        node,
    )


def _blast_radius_todos(case: SimpleNamespace) -> Probe:
    node = _todo(case, case.secret)
    project, path, location = f"proj-{case.namespace}", "src/eip_probe.py", _new_uuid(case)
    _create(
        case,
        "TodoLocation",
        {"uuid": location, "path": path, "project": project, "resolution_status": "resolved"},
    )
    _link(case, node, "HAS_LOCATION", location)
    reads = case.backend.structure_reads()
    return _probe(
        case,
        lambda: reads.query_blast_radius(project, [path], namespace=case.namespace)["open_todos"],
        node,
    )


# --------------------------------------------------------------------------- other row reads


def _list_in_window(case: SimpleNamespace) -> Probe:
    node = _entity(
        case,
        case.namespace,
        type="TEMPORAL",
        status="open",
        target_date=date.today().isoformat(),
        name=case.secret,
        content=case.secret,
    )
    temporal = case.backend.temporal()
    return _probe(case, lambda: temporal.list_in_window(namespace=case.namespace), node)


def _failed_error_signatures(case: SimpleNamespace) -> Probe:
    node = _new_uuid(case)
    _create(
        case,
        "Episodic",
        {
            "uuid": node,
            "namespace": case.namespace,
            "group_id": case.namespace,
            "processing_state": "FAILED",
            "processing_error": f"boom {case.secret}",
        },
        instants=("created_at",),
    )
    episodes = case.backend.episodes()
    return _probe(case, lambda: episodes.fetch_failed_error_signatures(200), node)


def _conflict_scan(case: SimpleNamespace) -> Probe:
    node = _entity(
        case,
        case.namespace,
        scope="PERSISTENT",
        freshness="ACTIVE",
        name=case.secret,
        content=case.secret,
    )
    return _probe(
        case,
        lambda: case.backend.find_conflict_scan_candidates(
            limit=50, cursor=None, namespace=case.namespace
        ),
        node,
    )


def _decay_listing(case: SimpleNamespace) -> Probe:
    node = _entity(
        case,
        case.namespace,
        scope="PERSISTENT",
        freshness="ACTIVE",
        edge_count=0,
        name=case.secret,
        content=case.secret,
    )
    return _probe(
        case,
        lambda: case.backend.consolidation().fetch_decay_candidates(
            "ACTIVE", min_days_since_accessed=-1, max_edge_count=5, limit=10_000
        ),
        node,
    )


def _missing_embedding_listing(case: SimpleNamespace) -> Probe:
    node = _new_uuid(case)
    _create(
        case,
        "Episodic",
        {
            "uuid": node,
            "namespace": case.namespace,
            "group_id": case.namespace,
            "content": case.secret,
            "processing_state": "READY",
        },
        instants=("created_at",),
    )
    episodes = case.backend.episodes()
    return _probe(
        case,
        lambda: episodes.list_episodes_missing_content_embedding(case.namespace, 10),
        node,
    )


def _retire_nomination(case: SimpleNamespace) -> Probe:
    node = _entity(
        case, case.namespace, scope="PERSISTENT", name=case.secret, content=case.secret
    )
    return _probe(
        case,
        lambda: case.backend.nominate_retire_candidates(
            namespace=case.namespace, idle_days=90, max_edge_count=3, scan_cap=50
        ),
        node,
    )


def _linked_memories(case: SimpleNamespace) -> Probe:
    node = _entity(case, case.namespace, name=case.secret, content=case.secret)
    project, path = f"proj-{case.namespace}", "src/eip_probe.py"
    struct = _entity(
        case, f"far-{case.namespace}", structure_project=project, structure_path=path,
        structure_role="module",
    )
    _link(case, node, "ANCHORED_TO", struct)
    reads = case.backend.structure_reads()
    return _probe(
        case,
        lambda: reads.query_linked_memories(project, [path], namespace=case.namespace),
        node,
    )


# --------------------------------------------------------------------------- artifact reads


def _list_artifacts(case: SimpleNamespace) -> Probe:
    node = _artifact(case, case.namespace, case.secret)
    artifacts = case.backend.work_artifacts()
    return _probe(case, lambda: artifacts.list_artifacts(namespace=case.namespace), node)


def _get_artifact(case: SimpleNamespace) -> Probe:
    node = _artifact(case, case.namespace, case.secret)
    artifacts = case.backend.work_artifacts()
    return _probe(case, lambda: artifacts.get_artifact(node, namespace=case.namespace), node)


def _open_questions(case: SimpleNamespace, marked: str) -> Probe:
    """Questions store no namespace, so the other-namespace fence is the default silo's."""
    owner = _artifact(case, case.namespace, "plain title")
    question = _new_uuid(case)
    _create(
        case,
        "OpenQuestion",
        {
            "test_id": question,
            "question_uuid": question,
            "ordinal": 1,
            "text": case.secret,
            "status": "open",
        },
    )
    _link(case, owner, "HAS_OPEN_QUESTION", question)
    artifacts = case.backend.work_artifacts()
    return _probe(
        case,
        lambda: artifacts.open_questions(artifact_uuid=owner, status=None),
        owner if marked == "artifact" else question,
        other_fence="default",
    )


def _open_questions_artifact_marker(case: SimpleNamespace) -> Probe:
    return _open_questions(case, "artifact")


def _open_questions_question_marker(case: SimpleNamespace) -> Probe:
    return _open_questions(case, "question")


def _relationships(case: SimpleNamespace, covered: str, *, incoming: bool = False) -> Probe:
    """The secret is the far artifact's title or the subject entity's name."""
    about = covered == "about"
    near = _artifact(case, case.namespace, "near title")
    far = _artifact(case, case.far_namespace, "far title" if about else case.secret)
    entity = _entity(
        case,
        case.subject_namespace,
        scope="PERSISTENT",
        name=case.secret if about else "subject name",
    )
    source, target = (far, near) if incoming else (near, far)
    _link(case, source, "SUPERSEDES", target)
    _link(case, near, "ABOUT", entity)
    artifacts = case.backend.work_artifacts()

    def read() -> Any:
        result = artifacts.artifact_relationships(near)
        if about:
            return result["subjects"]
        return result["incoming" if incoming else "outgoing"]

    marker, fence = {
        "near": (near, case.namespace),
        "far": (far, case.far_namespace),
        "about": (entity, case.subject_namespace),
    }[covered]
    return _probe(case, read, marker, fence=fence)


def _relationships_near_outgoing(case: SimpleNamespace) -> Probe:
    return _relationships(case, "near")


def _relationships_near_incoming(case: SimpleNamespace) -> Probe:
    return _relationships(case, "near", incoming=True)


def _relationships_far_outgoing(case: SimpleNamespace) -> Probe:
    return _relationships(case, "far")


def _relationships_far_incoming(case: SimpleNamespace) -> Probe:
    return _relationships(case, "far", incoming=True)


def _relationships_near_subject(case: SimpleNamespace) -> Probe:
    probe = _relationships(case, "about")
    near = case.uuids[0]
    return _probe(case, probe.read, near)


def _relationships_about_entity(case: SimpleNamespace) -> Probe:
    return _relationships(case, "about")


# --------------------------------------------------------------------------- View reads


def _create_turn(case: SimpleNamespace, turn_id: str) -> None:
    _create(
        case,
        "TurnEvidence",
        {
            "turn_id": turn_id,
            "namespace": case.namespace,
            "role": "user",
            "declarant": "user",
            "text": "source text",
            "evidence_finalized": True,
            "evidence_generation": 0,
        },
    )


def _view(case: SimpleNamespace, kind: str, *, episode: bool = False) -> SimpleNamespace:
    """A recallable scalar View of *kind*; the secret is its text.

    Its one source is a turn, or with ``episode`` a finalized :Episodic.
    """
    source = _new_uuid(case)
    if episode:
        _create(
            case,
            "Episodic",
            {
                "uuid": source,
                "namespace": case.namespace,
                "group_id": case.namespace,
                "content": "source text",
                "evidence_finalized": True,
                "evidence_generation": 0,
            },
            instants=("created_at",),
        )
    else:
        _create_turn(case, source)
    subject = _entity(case, case.namespace, scope="PERSISTENT", name="user")
    case.uuids.append(subject)
    views = case.backend.views()
    epoch = int(MemoryGraphAdapter(case.store).read_gate_fence(case.namespace).epoch)
    valid = "2020-01-01T00:00:00+00:00"
    common = {
        "subject": "user",
        "subject_uuid": subject,
        "attribute": case.secret,
        "scope": "",
        "value_kind": "status",
        "unit": "",
        "namespace": case.namespace,
        "read_epoch": epoch,
        "episode_uuids": [source],
    }
    if kind == "scalar_state":
        written = views.record_scalar_state(value=case.secret, valid_at=valid, **common)
    else:
        written = views.record_scalar_history(
            entries=[{
                "assertion_id": f"assert-{case.secret}",
                "operation": "absolute",
                "value": case.secret,
                "valid_at": valid,
                "episode_uuid": source,
            }],
            history_signature="sig",
            operation_counts={"absolute": 1},
            entry_count=1,
            first_valid_at=valid,
            last_valid_at=valid,
            recallable=True,
            **common,
        )
    case.uuids.append(written["uuid"])
    slot = {
        "subject_uuid": subject,
        "attribute": case.secret,
        "scope": "",
        "value_kind": "status",
        "unit": "",
        "namespace": case.namespace,
    }
    return SimpleNamespace(
        uuid=written["uuid"], source=source, subject=subject, views=views, slot=slot
    )


def _view_list_probe(case: SimpleNamespace, which: str, marked: str) -> Probe:
    kind = "scalar_state" if which == "list_views" else "scalar_history"
    view = _view(case, kind, episode=marked == "source_episode")
    reads: dict[str, Callable[[], Any]] = {
        "list_views": lambda: view.views.list_views(namespace=case.namespace),
        "recall_visible": lambda: view.views.list_recall_visible_scalar_history_views(
            subject_uuid=view.subject, namespace=case.namespace
        ),
        "for_namespace": lambda: view.views.list_scalar_history_views_for_namespace(
            namespace=case.namespace
        ),
    }
    return _probe(case, reads[which], view.uuid if marked == "view" else view.source)


def _view_getter_probe(case: SimpleNamespace, getter: str, marked: str) -> Probe:
    """A direct getter keeps returning the row; only ``recall_eligible`` follows the erase."""
    kind = "scalar_history" if getter == "fetch_scalar_history" else "scalar_state"
    view = _view(case, kind, episode=marked == "source_episode")

    def read() -> dict[str, Any]:
        return getattr(view.views, getter)(**view.slot)

    probe = _probe(case, read, view.uuid if marked == "view" else view.source)

    def recall_eligible() -> bool:
        row = read()
        assert row is not None and row["uuid"] == view.uuid, row
        return row["recall_eligible"]

    probe.visible = recall_eligible
    return probe


def _counter_probe(case: SimpleNamespace, which: str, marked: str) -> Probe:
    """A counter View, which can show a count taken from a source that is being erased."""
    source = _new_uuid(case)
    _create_turn(case, source)
    views = case.backend.views()
    written = views.record_counter(
        subject="user",
        counter=case.secret,
        value=3.0,
        namespace=case.namespace,
        read_epoch=int(MemoryGraphAdapter(case.store).read_gate_fence(case.namespace).epoch),
        valid_at="2020-01-01T00:00:00+00:00",
        episode_uuids=[source],
    )
    case.uuids.append(written["uuid"])
    reads: dict[str, Callable[[], Any]] = {
        "list_counters": lambda: views.list_counters(namespace=case.namespace),
        "history": lambda: views.history(
            subject="user", counter=case.secret, namespace=case.namespace
        ),
    }
    probe = _probe(case, reads[which], written["uuid"] if marked == "view" else source)
    probe.visible = lambda: bool(reads[which]())
    return probe


# --------------------------------------------------------------------------- candidate reads


def _candidate(case: SimpleNamespace, *, structured: bool = False) -> str:
    payload = None
    if structured:
        row = StructuredRow(
            attribute="pet_count",
            value_kind="count",
            unit="pets",
            operation="absolute",
            scope="",
            value="3",
            at="2026-01-01T00:00:00+00:00",
            quote=case.secret,
        )
        payload = StructuredCandidate(
            entity_uuid=str(uuid4()), mention=None, kind=None, relation=None, rows=(row,)
        )
    created = case.backend.candidates().create_candidate(
        content=case.secret,
        source="eip-test",
        cluster_id=f"cluster-{uuid4().hex}",
        label=case.secret,
        namespace=case.namespace,
        structured=payload,
    )
    node_uuid = str(created["uuid"])
    case.uuids.append(node_uuid)
    return node_uuid


def _list_candidates(case: SimpleNamespace) -> Probe:
    node = _candidate(case)
    candidates = case.backend.candidates()
    return _probe(case, lambda: candidates.list_candidates(namespace=case.namespace), node)


def _fetch_candidate(case: SimpleNamespace) -> Probe:
    node = _candidate(case)
    candidates = case.backend.candidates()
    return _probe(case, lambda: candidates.fetch_candidate(node, namespace=case.namespace), node)


def _fetch_structured_candidate(case: SimpleNamespace) -> Probe:
    node = _candidate(case, structured=True)
    candidates = case.backend.candidates()
    return _probe(case, lambda: candidates.fetch_candidate(node, namespace=case.namespace), node)


def _views_param(factory: Callable[..., Probe], which: str, marked: str) -> Any:
    return pytest.param(lambda case: factory(case, which, marked), id=f"{which}-{marked}_marker")


_VIEW_COVERS = ("view", "source", "source_episode")

_READS = [
    pytest.param(build, id=build.__name__.lstrip("_"))
    for build in (
        _list_todos,
        _get_todo,
        _search_by_query,
        _search_context_todos,
        _blast_radius_todos,
        _list_in_window,
        _failed_error_signatures,
        _conflict_scan,
        _decay_listing,
        _missing_embedding_listing,
        _retire_nomination,
        _linked_memories,
        _list_artifacts,
        _get_artifact,
        _open_questions_artifact_marker,
        _open_questions_question_marker,
        _relationships_near_outgoing,
        _relationships_near_incoming,
        _relationships_near_subject,
        _relationships_far_outgoing,
        _relationships_far_incoming,
        _relationships_about_entity,
        _list_candidates,
        _fetch_candidate,
        _fetch_structured_candidate,
    )
] + [
    _views_param(_view_list_probe, which, marked)
    for which in ("list_views", "recall_visible", "for_namespace")
    for marked in _VIEW_COVERS
] + [
    _views_param(_counter_probe, which, marked)
    for which in ("list_counters", "history")
    for marked in ("view", "source")
] + [
    _views_param(_view_getter_probe, getter, marked)
    for getter in (
        "fetch_scalar_state",
        "fetch_scalar_history",
        "fetch_current_scalar_view_for_slot",
    )
    for marked in _VIEW_COVERS
]


@pytest.mark.parametrize("build", _READS)
def test_read_shows_text_only_while_no_erase_covers_it(
    case: SimpleNamespace, build: Callable[[SimpleNamespace], Probe]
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


# --------------------------------------------------------------------------- by-id reads


@pytest.mark.parametrize(
    ("build", "id_key"),
    [
        pytest.param(_get_todo, "uuid", id="todo"),
        pytest.param(_get_artifact, "artifact_uuid", id="artifact"),
        pytest.param(_fetch_candidate, "uuid", id="candidate"),
        pytest.param(_fetch_structured_candidate, "uuid", id="structured_candidate"),
    ],
)
@pytest.mark.parametrize(
    ("cover", "reason"),
    [("marker", "erased"), ("fence", "erase_in_progress")],
)
def test_by_id_read_of_a_covered_row_says_why_and_keeps_its_id(
    case: SimpleNamespace,
    build: Callable[[SimpleNamespace], Probe],
    id_key: str,
    cover: str,
    reason: str,
) -> None:
    probe = build(case)
    clear = probe.read()
    assert not clear.get("withheld") and case.secret in repr(clear)

    if cover == "marker":
        _mark(case, probe.marker)
    else:
        _fence(case, probe.fence)
    row = probe.read()

    assert row is not None
    assert row["withheld"] == reason
    assert row[id_key] == probe.marker
    assert case.secret not in repr(row)
    if build is _fetch_structured_candidate:
        assert row["structured"] and "rows" not in row["structured"]


# --------------------------------------------------------------------------- recheck helper


def test_fetch_readable_ids_keeps_only_present_uncovered_ids(case: SimpleNamespace) -> None:
    readable = _entity(case, case.namespace, name="readable")
    marked = _entity(case, case.namespace, name="marked")
    fenced = _entity(case, case.far_namespace, name="fenced")
    episode = _new_uuid(case)
    _create(case, "Episodic", {"uuid": episode, "namespace": case.namespace})
    fenced_episode = _new_uuid(case)
    _create(case, "Episodic", {"uuid": fenced_episode, "namespace": case.far_namespace})
    missing = str(uuid4())
    ids = [readable, marked, fenced, episode, fenced_episode, missing, ""]
    assert fetch_readable_ids(case.store, ids, since=None) == {
        readable, marked, fenced, episode, fenced_episode,
    }

    _mark(case, marked)
    _fence(case, case.far_namespace)

    assert fetch_readable_ids(case.store, ids, since=None) == {readable, episode}
    assert case.backend.readable_ids(ids, since=None) == {readable, episode}


@pytest.mark.parametrize("marked", ["episode_uuid", "assertion_id", "subject_uuid"])
def test_fetch_readable_ids_covers_an_assertion_through_each_key(
    case: SimpleNamespace, marked: str
) -> None:
    keys = {name: _new_uuid(case) for name in ("episode_uuid", "assertion_id", "subject_uuid")}
    _create(case, "TypedAssertion", {**keys, "namespace": case.namespace})
    assertion = keys["assertion_id"]
    assert fetch_readable_ids(case.store, [assertion], since=None) == {assertion}

    _mark(case, keys[marked])

    assert fetch_readable_ids(case.store, [assertion], since=None) == set()


@pytest.mark.parametrize("episode", [False, True], ids=["turn", "episode"])
@pytest.mark.parametrize("kind", ["scalar_state", "scalar_history"])
def test_fetch_readable_ids_drops_a_view_whose_source_is_covered(
    case: SimpleNamespace, kind: str, episode: bool
) -> None:
    """The list reads hide such a View, so the recheck of an already read View must too."""
    view = _view(case, kind, episode=episode)
    assert fetch_readable_ids(case.store, [view.uuid], since=None) == {view.uuid}

    _mark(case, view.source)

    assert fetch_readable_ids(case.store, [view.uuid], since=None) == set()


@pytest.mark.parametrize("kind", ["as_of", "expired"])
@pytest.mark.parametrize("covered", [False, True], ids=["clear", "covered"])
@pytest.mark.asyncio
async def test_recall_recheck_judges_a_computed_row_by_its_assertions(
    case: SimpleNamespace, kind: str, covered: bool
) -> None:
    """An as-of or expiry row has a made-up id, so asking the store for it would always drop it."""
    keys = {name: _new_uuid(case) for name in ("episode_uuid", "assertion_id", "subject_uuid")}
    _create(case, "TypedAssertion", {**keys, "namespace": case.namespace})
    slot = (keys["subject_uuid"], "owned", "", "count", "")
    row = (_asof_candidate_uuid(case.namespace, "2026-03-01", *slot) if kind == "as_of"
           else _expiry_candidate_uuid(case.namespace, *slot))
    rows = [{"uuid": row, "source": CandidateSource.SCALAR_AUTHORITY}]
    verdicts = [ScalarAuthorityVerdict(
        kind=kind, status="leads", subject_uuid=slot[0], attribute="owned", scope="",
        value_kind="count", unit="", value=20, valid_at=None, view_uuid=None, has_foundation=True,
    )]
    since = dict(case.backend.namespace_erasure_epochs())
    if covered:
        _mark(case, keys["assertion_id"])

    dropped = await drop_erased_since_read(
        case.backend, rows, verdicts, since=since,
        computed_from={row: (keys["assertion_id"],)},
    )

    assert dropped == ({row} if covered else set())
    assert (len(rows), len(verdicts)) == ((0, 0) if covered else (1, 1))


# --------------------------------------------------------------------------- promote and reject


def _props(case: SimpleNamespace, node_uuid: str) -> dict[str, Any] | None:
    rows = case.store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN properties(n) AS p", params={"u": node_uuid}
    )
    return dict(rows[0]["p"]) if rows else None


def _cover(case: SimpleNamespace, cover: str, node_uuid: str) -> None:
    if cover == "marker":
        _mark(case, node_uuid)
    else:
        _fence(case, case.namespace)


@pytest.mark.parametrize(
    ("cover", "code"), [("marker", "erased"), ("fence", "erase_in_progress")]
)
def test_promote_of_a_covered_candidate_is_refused_and_changes_nothing(
    case: SimpleNamespace, cover: str, code: str
) -> None:
    node = _candidate(case)
    _cover(case, cover, node)
    before = _props(case, node)

    with pytest.raises(ErasedWriteRefusedError) as refused:
        case.backend.candidates().promote_candidate(
            node, namespace=case.namespace, name_embedding=[0.1, 0.2]
        )

    assert refused.value.code == code
    assert _props(case, node) == before
    assert before["scope"] == "CANDIDATE"


def test_promote_of_an_uncovered_candidate_makes_it_persistent(case: SimpleNamespace) -> None:
    node = _candidate(case)
    _fence(case, case.other_namespace)

    assert case.backend.candidates().promote_candidate(node, namespace=case.namespace) is True

    assert _props(case, node)["scope"] == "PERSISTENT"


def test_promote_of_a_missing_candidate_returns_false(case: SimpleNamespace) -> None:
    missing = str(uuid4())

    assert case.backend.candidates().promote_candidate(missing, namespace=case.namespace) is False


@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
@pytest.mark.parametrize("cover", ["marker", "fence"])
def test_reject_still_deletes_a_covered_candidate(
    case: SimpleNamespace, cover: str, structured: bool
) -> None:
    """``reject_candidate`` documents an unapproved candidate as rejectable; deleting adds no text."""
    node = _candidate(case, structured=structured)
    _cover(case, cover, node)

    assert case.backend.candidates().reject_candidate(node, namespace=case.namespace) is True

    assert _props(case, node) is None
