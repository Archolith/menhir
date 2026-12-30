"""Live stored-View baselines (#727 A0, #576 M0): the exact stored output of every built-in View path.

Plants the fixed corpus as durable typed assertions (no LLM), rebuilds through the real adapter /
service entry points, and freezes what `fetch_*` / `list_views` read back. Also freezes namespace
erasure and proves a foreign projection definition is left alone with zero extensions.

Online only; run with `--run-online` against a disposable Neo4j. Each test wipes the database FIRST
(the shared `test_neo4j_repo` fixture only wipes afterwards), so no golden depends on test order.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from menhir.domain.projection_lifecycle import ProjectionWorkToken
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.projection_lifecycle_repository import ProjectionLifecycleRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION
from menhir.services.scalar_projection_reconciliation import ScalarProjectionReconciler
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.event_fold import fold_events_to_timeline
from tests.view_baselines import corpus
from tests.view_baselines.golden import assert_matches_golden
from tests.view_baselines.normalize import normalize
from menhir.infrastructure.publish_fence import NEW_TEXT

pytestmark = [pytest.mark.online]

KEEP = [corpus.subject_uuid(ns, s) for ns in corpus.NAMESPACES for s in ("me", "cat")]
# Wall-clock keys written by the Views themselves; discovered from real output (see README).
TS_KEYS = (
    "created_at", "updated_at", "expired_at", "learned_at", "recorded_at", "ingested_at",
    "last_updated", "view_created_at", "view_updated_at", "last_accessed", "last_touched",
)
# Digests of random assertion ids: the entries they summarize are frozen in the same golden.
OPAQUE_KEYS = ("history_signature",)
KINDS = ("counter", "timeline", "admission_audit", "scalar_state", "scalar_history")
# counting mode per namespace: (counting_enabled, count_match)
MODE = {corpus.NS_A: (True, False), corpus.NS_B: (False, False), corpus.NS_MATCH: (True, True)}


def _norm(obj: Any) -> Any:
    return normalize(obj, keep=KEEP, ts_keys=TS_KEYS, opaque_keys=OPAQUE_KEYS, float_dp=4)


@pytest.fixture
def adapter(test_neo4j_repo):
    test_neo4j_repo.execute("MATCH (n) DETACH DELETE n")
    a = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    a.bootstrap_phase_one()
    a.activate_scalar_state()
    return a


def _plant(repo, namespace: str) -> None:
    timeline_eps = [e.episode_uuid for e in corpus.timeline_events(namespace) if e.episode_uuid]
    for ep in corpus.episodes(namespace) + timeline_eps:
        repo.execute(
            "MERGE (e:Episodic {uuid:$epi, namespace:$ns, group_id:$ns}) "
            "SET e.evidence_finalized = true, e.evidence_generation = 0",
            {"epi": ep, "ns": namespace},
        )
    for subject in corpus.subjects(namespace):
        repo.execute(
            "MERGE (e:Entity {uuid:$u}) SET e.name = $name, e.group_id = $ns",
            {"u": corpus.subject_uuid(namespace, subject), "name": subject, "ns": namespace},
        )


def populate(adapter, namespace: str, *, extras: bool = True,
             mode: tuple[bool, bool] | None = None) -> None:
    """Plant the corpus and rebuild every View kind for one namespace.

    `mode` (counting_enabled, count_match) overrides the namespace's MODE entry."""
    _plant(adapter.neo4j, namespace)
    for assertion in corpus.typed_assertions(namespace):
        res = adapter.record_typed_assertion(assertion, read_epoch=0)
        assert res, res
    counting, match = mode if mode is not None else MODE[namespace]
    service = adapter.scalar_state_service(
        scalar_history_enabled=True, counting_enabled=counting, count_match=match)
    for subject in corpus.subjects(namespace):
        uid = corpus.subject_uuid(namespace, subject)
        service.rebuild_scalar_state(uid, namespace=namespace, source=corpus.SOURCE, as_of=corpus.AS_OF)
        service.rebuild_scalar_history(uid, namespace=namespace, source=corpus.SOURCE, as_of=corpus.AS_OF)
    if not extras:
        return
    fold_events_to_timeline(
        graph_adapter=adapter, subject=corpus.TIMELINE_SUBJECT, events=corpus.timeline_events(namespace),
        namespace=namespace, source=corpus.SOURCE, embed=None, read_epoch=NEW_TEXT)
    adapter.record_counter(
        subject=corpus.COUNTER_SUBJECT, counter=corpus.COUNTER_NAME, value=corpus.COUNTER_VALUE,
        namespace=namespace, valid_at=corpus.COUNTER_VALID_AT, source=corpus.SOURCE, read_epoch=NEW_TEXT)
    adapter.record_admission_audit(
        subject="a0-user", namespace=namespace, requested_source="user", effective_source="agent",
        granted=False, turn_evidence_uuid=None, reason="a0-baseline")


def _slots(adapter, namespace: str, subject: str) -> list[tuple[str, str, str, str]]:
    uid = corpus.subject_uuid(namespace, subject)
    slots = {(s.attribute, s.scope, s.value_kind, s.unit)
             for s in corpus.SPECS[namespace] if s.subject == subject}
    for lister in (adapter._views.list_scalar_state_views, adapter._views.list_scalar_history_views):  # noqa: SLF001
        for v in lister(subject_uuid=uid, namespace=namespace):
            slots.add((v["attribute"], v["scope"], v["value_kind"], v.get("unit") or ""))
    return sorted(slots)


def _sorted_views(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`list_views` orders by valid_at only, so ties are arbitrary: sort here, never in the product."""
    rows = [{**r, "valid_at": "<write-time>"} if r.get("kind") == "admission_audit" else r for r in rows]
    return sorted(rows, key=lambda r: (str(r.get("kind")), str(r.get("subject")), str(r.get("name")),
                                       str(r.get("valid_at")), str(r.get("value"))))


def snapshot_scalar(adapter, namespace: str, fetch: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for subject in corpus.subjects(namespace):
        uid = corpus.subject_uuid(namespace, subject)
        for attribute, scope, kind, unit in _slots(adapter, namespace, subject):
            view = getattr(adapter._views, fetch)(  # noqa: SLF001
                subject_uuid=uid, attribute=attribute, scope=scope, value_kind=kind, unit=unit,
                namespace=namespace)
            out[f"{subject}|{attribute}|{scope}|{kind}|{unit}"] = view
    return out


def raw_view_nodes(adapter, namespace: str) -> list[dict[str, Any]]:
    """Every stored View node of a namespace (all kinds, all versions) with its raw properties."""
    rows = adapter.neo4j.execute(
        "MATCH (n:Entity {is_view:true}) WHERE n.group_id = $ns RETURN properties(n) AS p",
        {"ns": namespace})
    nodes = [{k: v for k, v in r["p"].items() if k != "name_embedding"} for r in rows]
    for node in nodes:
        if node.get("view_kind") == "admission_audit":
            node["valid_at"] = "<write-time>"            # the audit View is stamped with now()
        if node.get("view_kind") == "scalar_history":
            for digest in ("view_sig", "sh_signature"):   # digests of random assertion ids
                node[digest] = "<opaque>"
    return sorted(nodes, key=lambda p: (str(p.get("view_kind")), str(p.get("view_key")),
                                        str(p.get("valid_at")), str(p.get("view_current")),
                                        str(p.get("view_value"))))


def raw_view_edges(adapter, namespace: str) -> list[dict[str, Any]]:
    """Every edge leaving a View node (provenance), identified by the stable keys of both ends."""
    rows = adapter.neo4j.execute(
        "MATCH (v:Entity {is_view:true})-[r]->(m) WHERE v.group_id = $ns "
        "RETURN v.view_key AS view_key, v.view_current AS view_current, v.valid_at AS v_valid_at, "
        "type(r) AS rel, labels(m) AS labels, properties(r) AS rprops, "
        "coalesce(m.claim_key, m.turn_id, m.uuid) AS target",
        {"ns": namespace})
    edges = [dict(r) for r in rows]
    return sorted(edges, key=lambda e: (str(e["view_key"]), str(e["v_valid_at"]), str(e["rel"]),
                                        str(e["target"])))


def snapshot_all(adapter, namespace: str) -> dict[str, Any]:
    """Every built-in View of a namespace, as read back by the real fetch/list surfaces."""
    snap: dict[str, Any] = {
        "scalar_state": snapshot_scalar(adapter, namespace, "fetch_scalar_state"),
        "scalar_history": snapshot_scalar(adapter, namespace, "fetch_scalar_history"),
        "list_views": {k: _sorted_views(adapter._views.list_views(  # noqa: SLF001
            kind=k, namespace=namespace, limit=500)) for k in KINDS},
    }
    snap["raw_nodes"] = raw_view_nodes(adapter, namespace)
    snap["raw_edges"] = raw_view_edges(adapter, namespace)
    snap["timeline"] = adapter.fetch_timeline(subject=corpus.TIMELINE_SUBJECT, namespace=namespace)
    snap["counter"] = adapter.fetch_counter(
        subject=corpus.COUNTER_SUBJECT, counter=corpus.COUNTER_NAME, namespace=namespace)
    return snap


# ---------------------------------------------------------------------------- stored baselines

def test_stored_scalar_state_baseline(adapter):
    populate(adapter, corpus.NS_A)
    snap = snapshot_all(adapter, corpus.NS_A)
    present = {k: v for k, v in snap["scalar_state"].items() if v is not None}
    assert present["me|owned||count|"]["value"] in (40, "40", 40.0)
    assert snap["scalar_state"]["me|wake||clock_time|"] is None        # retraction: no current View
    assert snap["scalar_state"]["me|savings||count|"] is None          # no anchor: abstained
    payload = {"scalar_state": snap["scalar_state"],
               "list_views_scalar_state": snap["list_views"]["scalar_state"]}
    assert_matches_golden("stored_scalar_state", _norm(payload))


def test_stored_scalar_history_baseline(adapter):
    populate(adapter, corpus.NS_A)
    snap = snapshot_all(adapter, corpus.NS_A)
    assert any(v is not None for v in snap["scalar_history"].values())
    payload = {"scalar_history": snap["scalar_history"],
               "list_views_scalar_history": snap["list_views"]["scalar_history"]}
    assert_matches_golden("stored_scalar_history", _norm(payload))


def test_stored_counted_baseline(adapter):
    """Counting modes live in separate namespaces (rebuilt once each, so no state carries over):
    a0-base-a counting ON, a0-base-b counting OFF (occurrences planted but ignored), a0-count-match
    count_match=True."""
    for ns in (corpus.NS_A, corpus.NS_B, corpus.NS_MATCH):
        populate(adapter, ns, extras=False)
    payload: dict[str, Any] = {}
    for ns, label in ((corpus.NS_A, "on"), (corpus.NS_B, "off"), (corpus.NS_MATCH, "match")):
        state = snapshot_scalar(adapter, ns, "fetch_scalar_state")
        history = snapshot_scalar(adapter, ns, "fetch_scalar_history")
        counted_slots = ("museum", "concert", "gym", "kit", "dog_walks")
        payload[label] = {
            "scalar_state": {k: v for k, v in state.items() if any(c in k for c in counted_slots)},
            "scalar_history": {k: v for k, v in history.items() if any(c in k for c in counted_slots)},
        }
    off = payload["off"]["scalar_state"]
    assert all(v is None for k, v in off.items() if "museum" in k)
    assert any(v is not None for k, v in payload["on"]["scalar_state"].items() if "museum" in k)
    assert any(v is not None for k, v in payload["match"]["scalar_state"].items())
    assert_matches_golden("stored_counted", _norm(payload))


def test_stored_raw_properties_baseline(adapter):
    """Every stored View node property and provenance edge, all three counting-mode namespaces."""
    for ns in (corpus.NS_A, corpus.NS_B, corpus.NS_MATCH):
        populate(adapter, ns)
    payload = {ns: {"nodes": raw_view_nodes(adapter, ns), "edges": raw_view_edges(adapter, ns)}
               for ns in (corpus.NS_A, corpus.NS_B, corpus.NS_MATCH)}
    kinds = {n.get("view_kind") for n in payload[corpus.NS_A]["nodes"]}
    assert kinds == set(KINDS), kinds
    assert payload[corpus.NS_A]["edges"], "no provenance edges were drawn"
    assert_matches_golden("stored_raw_properties", _norm(payload))


def test_stored_timeline_and_counter_baseline(adapter):
    populate(adapter, corpus.NS_A)
    snap = snapshot_all(adapter, corpus.NS_A)
    assert snap["timeline"] is not None and snap["counter"] is not None
    payload = {"timeline": snap["timeline"], "counter": snap["counter"],
               "list_views_timeline": snap["list_views"]["timeline"],
               "list_views_counter": snap["list_views"]["counter"]}
    assert_matches_golden("stored_timeline_counter", _norm(payload))


def test_stored_admission_audit_baseline(adapter):
    """One typed call with the production kwargs of ingest_intake (denial, telemetry silo). Only
    `verdict_id` (uuid4) is random and the normalizer numbers it."""
    res = adapter.record_admission_audit(
        subject="a0-user", namespace="agent-status", requested_source="user",
        effective_source="agent", granted=False, turn_evidence_uuid=None, reason="a0-baseline")
    assert res
    views = adapter._views.list_views(  # noqa: SLF001
        kind="admission_audit", namespace="agent-status", limit=50, include_operator=True)
    rows = adapter.neo4j.execute(
        "MATCH (n:Entity {view_kind:'admission_audit'}) RETURN properties(n) AS p ORDER BY n.uuid")
    props = [{k: v for k, v in r["p"].items() if k not in ("name_embedding",)} for r in rows]
    # `valid_at` of an audit View is the write time (now), so it is wall-clock here
    payload = normalize({"list_views": _sorted_views(views), "properties": props}, keep=KEEP,
                        ts_keys=TS_KEYS + ("valid_at",), opaque_keys=OPAQUE_KEYS, float_dp=4)
    assert_matches_golden("stored_admission_audit", payload)


def test_rebuild_is_idempotent(adapter):
    populate(adapter, corpus.NS_A)
    first = _norm(snapshot_all(adapter, corpus.NS_A))
    service = adapter.scalar_state_service(
        scalar_history_enabled=True, counting_enabled=True, count_match=False)
    for subject in corpus.subjects(corpus.NS_A):
        uid = corpus.subject_uuid(corpus.NS_A, subject)
        service.rebuild_scalar_state(uid, namespace=corpus.NS_A, source=corpus.SOURCE, as_of=corpus.AS_OF)
        service.rebuild_scalar_history(uid, namespace=corpus.NS_A, source=corpus.SOURCE, as_of=corpus.AS_OF)
    second = _norm(snapshot_all(adapter, corpus.NS_A))
    assert second == first


# ---------------------------------------------------------------------------- erasure

def test_namespace_erasure_baseline(adapter, test_neo4j_repo, tmp_path):
    for ns in (corpus.NS_A, corpus.NS_B):
        populate(adapter, ns)
    before_b = _norm(snapshot_all(adapter, corpus.NS_B))
    before_a = _norm(snapshot_all(adapter, corpus.NS_A))
    assert any(before_a["list_views"][k] for k in KINDS)

    db = tmp_path / "erasure.db"
    McpTelemetryStore(db_path=db)._ensure_ready()  # noqa: SLF001
    coord = ErasureCoordinator(
        graph_adapter=MemoryGraphAdapter(neo4j=test_neo4j_repo),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    result = coord.erase_namespace(corpus.NS_A)
    assert result["reason"] == ERASED, result

    def listing(ns: str) -> dict[str, Any]:
        return {k: _norm(_sorted_views(adapter._views.list_views(  # noqa: SLF001
            kind=k, namespace=ns, limit=500, include_operator=True))) for k in KINDS}

    after_a, after_b = listing(corpus.NS_A), listing(corpus.NS_B)
    assert all(rows == [] for rows in after_a.values()), after_a
    assert _norm(snapshot_all(adapter, corpus.NS_B)) == before_b       # B untouched, byte for byte
    assert any(after_b[k] for k in KINDS)
    remaining = test_neo4j_repo.execute(
        "MATCH (n) WHERE n.group_id = $ns OR n.namespace = $ns RETURN count(n) AS c",
        {"ns": corpus.NS_A})
    assert int(remaining[0]["c"]) == 0
    assert_matches_golden("erasure_after", {"a0-base-a": after_a, "a0-base-b": after_b})


# ---------------------------------------------------------------------------- absent extension

def _work_properties(repo, work_key: str) -> dict[str, Any]:
    rows = repo.execute(
        "MATCH (w:ProjectionWorkState {work_key:$key}) RETURN properties(w) AS p", {"key": work_key})
    assert len(rows) == 1, rows
    return dict(rows[0]["p"])


def test_unregistered_projection_work_is_left_pending_and_builtin_views_untouched(adapter):
    """Zero extensions: work queued for an unknown definition is neither certified, retired nor
    quarantined by the built-in drain, and the built-in View snapshot does not change."""
    populate(adapter, corpus.NS_A)
    repo = adapter.neo4j
    lifecycle = ProjectionLifecycleRepository(repo)
    lifecycle.activate()
    unknown_def = dataclasses.replace(
        SCALAR_STATE_PROJECTION, definition_id="a0.unknown", output_view_kind="a0_unknown")
    lifecycle.publish_definition(SCALAR_STATE_PROJECTION, semantic_hash="a0-scalar")
    lifecycle.publish_definition(unknown_def, semantic_hash="a0-unknown")

    drained: list[ProjectionWorkToken] = []

    def materialize(_tx, token: ProjectionWorkToken) -> str:
        drained.append(token)
        return "a0-materialized"

    reconciler = ScalarProjectionReconciler(lifecycle, materializer=materialize)
    rows = [r for r in corpus.offline_rows(corpus.NS_A, "me") if r["attribute"] == "owned"][:1]
    (scalar_token,) = reconciler.dirty_assertions(rows, reason="a0")
    (unknown_token,) = lifecycle.dirty_targets(unknown_def, [scalar_token.target], reason="a0-unregistered")
    unknown_before = _work_properties(repo, unknown_token.work_key)
    views_before = _norm(snapshot_all(adapter, corpus.NS_A))

    committed = reconciler.drain_pending(operation_id="a0-drain")

    assert [c.token for c in committed] == [scalar_token]
    assert drained == [scalar_token]                       # the unknown token never reached a materializer
    assert lifecycle.pending(definition_id="a0.unknown", limit=10) == (unknown_token,)
    assert lifecycle.quarantined_pending_count(definition_id="a0.unknown") == 0
    assert _work_properties(repo, unknown_token.work_key) == unknown_before   # not certified, retired, or fenced
    assert _norm(snapshot_all(adapter, corpus.NS_A)) == views_before
