"""Live A/B operation matrix parity tests across Neo4j and FalkorDBLite (#109).

Every test runs against BOTH disposable Neo4j and disposable FalkorDBLite via
``build_graph_backend(store)``, exercising named ``GraphBackend`` operations not
yet covered by ``test_falkor_named_operation_parity.py`` or the replay/projection
parity suites — including refusal, fencing, withholding, and durable state.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import math
from pathlib import Path
from typing import Any
from uuid import uuid4

from neo4j.exceptions import TransientError
import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.project_identity_binding import (
    BindingState,
    IdentityBindingConflict,
    IdentityRootContested,
    binding_host,
    root_key_for,
)
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.publish_fence import ClaimFence, FenceLost, GateFence
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    admit_structure_writer,
    release_structure_writer,
)


@pytest.fixture(params=["neo4j", "falkor"])
def matrix_store(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"falkordblite not installed on this host: {exc}")
    repo = FalkorLiteRepository(tmp_path / "operation-matrix.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _ts(backend_name: str, dt: datetime) -> Any:
    """Return an engine-appropriate instant value for Cypher parameters."""
    if backend_name == "falkor":
        return encode_instant(dt.astimezone(UTC))
    return dt.astimezone(UTC)


def _ts_expr(backend_name: str, param: str) -> str:
    """Cypher expression storing an instant parameter on each engine."""
    return f"${param}" if backend_name == "falkor" else f"datetime(${param})"


def _vec_expr(backend_name: str, param: str) -> str:
    """Cypher expression storing a vector parameter on each engine."""
    return f"vecf32(${param})" if backend_name == "falkor" else f"${param}"


def _iso_param(backend_name: str, dt: datetime) -> str:
    return encode_instant(dt.astimezone(UTC))


@pytest.mark.online
@pytest.mark.parametrize("case", [
    "eligible", "same_value_tie", "conflicting_tie", "unverified", "erased", "tombstoned",
])
def test_scalar_suppression_selects_only_eligible_grounded_authority(
    matrix_store: Neo4jRepository | FalkorLiteRepository, case: str,
) -> None:
    backend = build_graph_backend(matrix_store)
    ns = "r6-suppression-" + uuid4().hex
    old = datetime(2020, 1, 1, tzinfo=UTC)
    head = datetime(2021, 1, 1, tzinfo=UTC)
    ts = _ts_expr(backend.name, "valid_at")
    matrix_store.execute(
        """
        CREATE (stale:Episodic {uuid: $ns + '-old', group_id: $ns})
        CREATE (:Episodic {uuid: $ns + '-head', group_id: $ns})
        CREATE (:Episodic {uuid: $ns + '-extra', group_id: $ns})
        CREATE (stale)-[:MENTIONS]->(:Entity {uuid: $ns + '-memory', group_id: $ns})
        CREATE (:Entity {uuid: $ns + '-view', group_id: $ns, view_kind: 'scalar_state',
                         view_subject_uuid: $ns + '-subject', view_current: true,
                         ss_attribute: 'owned', ss_scope: '', ss_kind: 'count', ss_unit: ''})
        """, {"ns": ns},
    )

    def setter(
        suffix: str, when: datetime, *, value: str = "37", source: str = "extra",
        superseded: bool = False, pending: bool = False, tier: str = "user",
    ) -> None:
        matrix_store.execute(
            f"""
            CREATE (:TypedAssertion {{assertion_id: $id, namespace: $ns, subject_uuid: $ns + '-subject',
                        episode_uuid: $episode, attribute: 'owned', scope: '', value_kind: 'count',
                        unit: '', operation: 'absolute', value_json: $value, evidence_tier: $tier,
                        valid_at: {ts}, superseded: $superseded, activation_pending: $pending}})
            """, {
                "id": ns + suffix, "ns": ns, "episode": ns + "-" + source,
                "value": value, "valid_at": _iso_param(backend.name, when),
                "superseded": superseded, "pending": pending, "tier": tier,
            },
        )

    setter("-00", old, value="20", source="old")
    setter("-10", head, source="head")
    if case == "eligible":
        setter("-99", head, value="59", superseded=True)
        setter("-98", head + timedelta(days=1), value="58", pending=True)
        setter("-97", datetime(2099, 12, 1, tzinfo=UTC), value="57")
    elif case == "same_value_tie":
        setter("-20", head, tier="agent")
    elif case == "conflicting_tie":
        setter("-05", head, value="56")
    elif case == "unverified":
        setter("-20", head + timedelta(days=1), value="55", source="not-present")
    elif case == "erased":
        setter("-20", head + timedelta(days=1), value="54")
        matrix_store.execute(
            "CREATE (:ErasureMarker {subject_uuid: $id})", {"id": ns + "-extra"},
        )
    else:
        setter("-20", head + timedelta(days=1), value="53")
        matrix_store.execute(
            "MATCH (a:TypedAssertion {assertion_id: $id}) SET a.erased_at = 'erased'",
            {"id": ns + "-20"},
        )

    rows = backend.suppressible_provenance(namespace=ns, candidate_uuids=[ns + "-memory"])
    expected = ["37"] if case in {"eligible", "same_value_tie"} else []
    assert [row["view_value"] for row in rows] == expected
    if case == "same_value_tie":
        assert rows[0]["evidence_tier"] == "agent"


@pytest.mark.online
def test_synthetic_contributors_filter_before_page_and_bound_total_proof(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

    tag = "r6-contributors-" + uuid4().hex
    matrix_store.execute(
        """
        CREATE (:TypedAssertion {assertion_id: $tag + '-withheld', namespace: $tag,
                                 episode_uuid: $tag + '-omitted-source', operation: 'absolute'})
        CREATE (:TypedAssertion {assertion_id: $tag + '-first', namespace: $tag,
                                 episode_uuid: $tag + '-visible-source', operation: 'absolute'})
        CREATE (:TypedAssertion {assertion_id: $tag + '-second', namespace: $tag,
                                 episode_uuid: '', operation: 'absolute'})
        CREATE (:TurnEvidence {turn_id: $tag + '-visible-source', namespace: $tag, text: 'Verified receipt'})
        """, {"tag": tag},
    )
    repo = TypedAssertionRepository(matrix_store)
    ids = [tag + suffix for suffix in ("-withheld", "-first", "-second")]
    short = repo.fetch_assertion_contributors(assertion_ids=ids, namespace=tag, limit=1)
    long = repo.fetch_assertion_contributors(
        assertion_ids=ids + [f"{tag}-unread-{i}" for i in range(60)], namespace=tag, limit=1,
    )

    assert short["total"] == 2 and long["total"] is None
    assert short["contributors"] == long["contributors"]
    assert [row["assertion_id"] for row in short["contributors"]] == [tag + "-first"]
    assert short["contributors"][0]["turn_text"] == "Verified receipt"
    for result in (short, long):
        assert result["truncated"] and result["next_offset"] is None


@pytest.mark.online
def test_same_slot_freshness_proves_an_ordinary_scoped_event(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    from menhir.infrastructure.view_repository import ViewRepository

    engine = build_graph_backend(matrix_store).name
    tag = "r7-same-slot-" + uuid4().hex
    valid_at = _iso_param(engine, datetime(2020, 6, 1, tzinfo=UTC))
    ts = _ts_expr(engine, "valid_at")
    rows = matrix_store.execute(
        f"""
        CREATE (:TurnEvidence {{turn_id: $tag + '-turn', namespace: $tag}})
        CREATE (a:TypedAssertion {{
            assertion_id: $tag + '-observation', namespace: $tag, subject_uuid: $tag + '-subject',
            episode_uuid: $tag + '-turn', attribute: 'postcard_count', value_kind: 'count',
            operation: 'occurrence', valid_at: {ts}
        }})
        RETURN a.assertion_id AS assertion_id, a.subject_uuid AS subject_uuid,
               a.attribute AS attribute, a.value_kind AS value_kind, a.operation AS operation,
               toString(a.valid_at) AS valid_at
        """,
        {"tag": tag, "valid_at": valid_at},
    )
    observations = [dict(row) for row in rows]
    assert ViewRepository(matrix_store).verify_scalar_observation_sources(
        observations, namespace=tag,
    ) == {tag + "-observation"}


@pytest.mark.online
def test_scoped_adjacency_accepts_new_correlation_from_writer(matrix_store) -> None:
    """Use the real writer on a normal same-project pair, not a pre-stamped edge fixture."""
    from menhir.infrastructure.correlation_queries import CorrelationRepository
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    namespace = f"r3-writer-{uuid4().hex}"
    a, b = sorted((uuid4().hex, uuid4().hex))
    matrix_store.execute(
        """
        CREATE (:Entity {uuid: $a, group_id: $namespace, namespace: $namespace})
        CREATE (:Entity {uuid: $b, group_id: $namespace, namespace: $namespace})
        """,
        params={"a": a, "b": b, "namespace": namespace},
    )
    writer = CorrelationRepository(matrix_store)
    assert writer.create_related_to_edge(a, b, similarity=0.75, write_namespace=namespace)
    assert not writer.create_related_to_edge(b, a, similarity=0.5, write_namespace=namespace)
    rows = MemoryQueryRepository(matrix_store).fetch_adjacency_pairs([a, b], namespace=namespace)
    assert [(row["source"], row["target"], row["weight"]) for row in rows] == [(a, b, 0.75)]


@pytest.mark.online
def test_scoped_adjacency_accepts_new_conflict_bridge_from_writer(matrix_store) -> None:
    """The normal scoped conflict path creates a bridge readable without fixture ownership."""
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    namespace = f"r3-bridge-{uuid4().hex}"
    a, b = sorted((uuid4().hex, uuid4().hex))
    former = uuid4().hex
    matrix_store.execute(
        """
        CREATE (a:Entity {uuid: $a, namespace: $namespace, group_id: $namespace})
        CREATE (b:Entity {uuid: $b, namespace: $namespace, group_id: $namespace})
        CREATE (n:Entity {uuid: $former, namespace: $namespace, group_id: $namespace, freshness: 'GONE'})
        CREATE (n)-[:RELATES_TO]->(a)
        CREATE (n)-[:RELATES_TO]->(b)
        """,
        params={"a": a, "b": b, "former": former, "namespace": namespace},
    )
    result = build_graph_backend(matrix_store).consolidation().bridge_edges_for_nodes_detailed(
        [former], namespace=namespace,
    )
    assert result["edges_bridged"] == 1
    rows = MemoryQueryRepository(matrix_store).fetch_adjacency_pairs([a, b], namespace=namespace)
    assert [(row["source"], row["target"], row["weight"]) for row in rows] == [(a, b, 1.0)]


# ---------------------------------------------------------------------------
# Group 1: Schema, Introspection & Namespace Inventory
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_schema_bootstrap_readiness_and_namespace_inventory_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(matrix_store)
    if isinstance(matrix_store, Neo4jRepository):
        # The Neo4j test database is reused, and DETACH DELETE keeps indexes: an earlier test in
        # this worker may already have installed the scalar-state schema asserted absent below.
        from menhir.infrastructure.schema import SCALAR_STATE_REQUIRED_INDEXES

        rows = matrix_store.execute(
            "SHOW INDEXES YIELD name, owningConstraint WHERE name IN $names "
            "RETURN name, owningConstraint",
            params={"names": list(SCALAR_STATE_REQUIRED_INDEXES)},
        )
        for row in rows:
            if row["owningConstraint"]:
                matrix_store.execute(f"DROP CONSTRAINT `{row['owningConstraint']}` IF EXISTS")
            else:
                matrix_store.execute(f"DROP INDEX `{row['name']}` IF EXISTS")

    backend.bootstrap_phase_one(require_graphiti=False, schema_only=True)
    assert backend.phase_one_schema_ready(require_graphiti=False, schema_only=True) is True
    assert backend.scalar_state_schema_ready() is False
    assert isinstance(backend.ensure_evidence_lifecycle_schema(), dict)
    assert isinstance(backend.ensure_vector_indexes(embedding_dimensions=2), dict)
    assert isinstance(backend.retire_obsolete_indexes(), list)

    ns = f"ns-inv-{uuid4().hex[:8]}"
    other_ns = f"ns-other-{uuid4().hex[:8]}"
    sess_a = f"sess-a-{uuid4().hex[:8]}"
    sess_b = f"sess-b-{uuid4().hex[:8]}"
    e1, e2, ep_pending, ep_enriching, ep_ready, ep_failed, ep_other = (
        f"u-{uuid4().hex}" for _ in range(7)
    )
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    now_iso = _iso_param(backend.name, now)
    ts = _ts_expr(backend.name, "now")

    matrix_store.execute(
        f"""
        CREATE (:Entity {{uuid: $e1, name: 'Alpha', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', user_flagged: true}})
        CREATE (:Entity {{uuid: $e2, name: 'Beta', namespace: $other_ns, group_id: $other_ns,
                          scope: 'PERSISTENT'}})
        CREATE (:Episodic {{uuid: $ep_p, content: 'p', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', session_id: $sa, processing_state: 'PENDING',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $ep_e, content: 'e', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', session_id: $sb, processing_state: 'ENRICHING',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $ep_r, content: 'r', namespace: $ns, group_id: $ns,
                            scope: 'PROMOTED', session_id: $sa, processing_state: 'READY',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $ep_f, content: 'f', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', session_id: $sa, processing_state: 'FAILED',
                            processing_completed_at: {ts}, created_at: {ts}}})
        CREATE (:Episodic {{uuid: $ep_o, content: 'o', namespace: $other_ns, group_id: $other_ns,
                            scope: 'SESSION', session_id: $sb, processing_state: 'PENDING',
                            created_at: {ts}}})
        CREATE (t:TurnEvidence {{turn_id: $tid, namespace: $ns, role: 'user',
                                 content: 'turn body', created_at: {ts}}})
        WITH t
        MATCH (p:Episodic {{uuid: $ep_r}})
        CREATE (p)-[:ADMITTED_ON]->(t)
        """,
        {
            "ns": ns,
            "other_ns": other_ns,
            "sa": sess_a,
            "sb": sess_b,
            "e1": e1,
            "e2": e2,
            "ep_p": ep_pending,
            "ep_e": ep_enriching,
            "ep_r": ep_ready,
            "ep_f": ep_failed,
            "ep_o": ep_other,
            "tid": f"turn-{uuid4().hex}",
            "now": now_iso,
        },
    )

    assert backend.count_namespace(ns, namespace=ns) == 6
    by_label = backend.count_namespace_by_label(ns, namespace=ns)
    assert by_label.get("Entity") == 1
    assert by_label.get("Episodic") == 4
    assert by_label.get("TurnEvidence") == 1

    captured = set(backend.capture_namespace_uuids(ns, namespace=ns))
    assert captured == {e1, ep_pending, ep_enriching, ep_ready, ep_failed}

    ns_map = backend.fetch_node_namespaces([e1, e2, "missing-uuid"])
    assert ns_map == {e1: ns, e2: other_ns}

    assert backend.count_pending_episodes(session_id=sess_a) == 1
    assert backend.count_pending_episodes(session_id=sess_b) == 2
    assert backend.count_pending_episodes() >= 3

    overview = backend.fetch_memory_overview(namespace=ns)
    assert overview["total_memories"] == 5
    assert overview["entity_count"] == 1
    assert overview["episode_count"] == 4
    assert overview["flagged_count"] == 1
    assert overview["pending_count"] == 1
    assert overview["enriching_count"] == 1
    assert overview["ready_count"] == 1
    assert overview["failed_count"] == 1
    assert overview["turn_evidence_count"] == 1
    assert overview["admission_edge_count"] == 1


# ---------------------------------------------------------------------------
# Group 2: Flagged Pins, Recent Memories & Session Neighbors
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_flagged_pins_recent_memories_and_session_neighbors_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(matrix_store)
    ns = f"ns-flag-{uuid4().hex[:8]}"
    other_ns = f"ns-flag-other-{uuid4().hex[:8]}"
    ws = f"ws-{uuid4().hex[:6]}"
    sess = f"sess-nb-{uuid4().hex[:8]}"
    base = datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC)

    p_general, p_ws, p_ret, p_other = (f"pin-{uuid4().hex}" for _ in range(4))
    eps = [f"ep-{i}-{uuid4().hex}" for i in range(5)]

    ts0 = _ts_expr(backend.name, "t0")
    ts1 = _ts_expr(backend.name, "t1")
    ts2 = _ts_expr(backend.name, "t2")
    ts3 = _ts_expr(backend.name, "t3")
    ts4 = _ts_expr(backend.name, "t4")

    matrix_store.execute(
        f"""
        CREATE (:Entity {{uuid: $pg, name: 'General Pin', summary: 'general rule',
                          namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                          user_flagged: true, bootstrap_scope: 'general',
                          created_at: {ts0}}})
        CREATE (:Entity {{uuid: $pws, name: 'Workspace Pin', summary: 'ws rule',
                          namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                          user_flagged: true, bootstrap_scope: $ws_scope,
                          created_at: {ts1}}})
        CREATE (:Entity {{uuid: $pret, name: 'Retention Only', summary: 'retain',
                          namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                          user_flagged: true,
                          created_at: {ts2}}})
        CREATE (:Entity {{uuid: $poth, name: 'Other NS Pin', summary: 'other',
                          namespace: $other_ns, group_id: $other_ns, scope: 'PERSISTENT',
                          user_flagged: true, bootstrap_scope: 'general',
                          created_at: {ts3}}})
        CREATE (:Episodic {{uuid: $e0, content: 'turn 0', source: 'chat', session_id: $sess,
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            reference_time: {ts0}, created_at: {ts0}}})
        CREATE (:Episodic {{uuid: $e1, content: 'turn 1', source: 'chat', session_id: $sess,
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            reference_time: {ts1}, created_at: {ts1}}})
        CREATE (:Episodic {{uuid: $e2, content: 'turn 2', source: 'chat', session_id: $sess,
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            reference_time: {ts2}, created_at: {ts2}}})
        CREATE (:Episodic {{uuid: $e3, content: 'turn 3', source: 'chat', session_id: $sess,
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            reference_time: {ts3}, created_at: {ts3}}})
        CREATE (:Episodic {{uuid: $e4, content: 'turn 4', source: 'tool', session_id: $sess,
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            reference_time: {ts4}, created_at: {ts4}}})
        """,
        {
            "ns": ns,
            "other_ns": other_ns,
            "ws_scope": f"workspace:{ws}",
            "sess": sess,
            "pg": p_general,
            "pws": p_ws,
            "pret": p_ret,
            "poth": p_other,
            "e0": eps[0],
            "e1": eps[1],
            "e2": eps[2],
            "e3": eps[3],
            "e4": eps[4],
            "t0": _iso_param(backend.name, base),
            "t1": _iso_param(backend.name, base + timedelta(minutes=1)),
            "t2": _iso_param(backend.name, base + timedelta(minutes=2)),
            "t3": _iso_param(backend.name, base + timedelta(minutes=3)),
            "t4": _iso_param(backend.name, base + timedelta(minutes=4)),
        },
    )

    # Workspace-scoped bootstrap pins return general + workspace:<ws>, excluding retention-only and other_ns.
    flagged = backend.fetch_flagged_memories(limit=10, workspace=ws, namespace=ns)
    assert {row["uuid"] for row in flagged} == {p_general, p_ws}

    counts = backend.fetch_flagged_pin_counts(workspace=ws, namespace=ns)
    assert counts == {"general": 1, f"workspace:{ws}": 1}

    v1 = backend.fetch_flagged_memory_bootstrap_version(workspace=ws, namespace=ns)
    v1_repeat = backend.fetch_flagged_memory_bootstrap_version(workspace=ws, namespace=ns)
    assert isinstance(v1, str) and len(v1) > 0
    assert v1 == v1_repeat

    # Adding a pin changes the bootstrap version deterministically on both engines.
    second_ws = f"pin2-{uuid4().hex}"
    matrix_store.execute(
        f"CREATE (:Entity {{uuid: $u, name: 'Second WS Pin', summary: 'new ws rule', "
        f"namespace: $ns, group_id: $ns, scope: 'PERSISTENT', user_flagged: true, "
        f"bootstrap_scope: $ws_scope, created_at: {ts4}}})",
        {
            "u": second_ws,
            "ns": ns,
            "ws_scope": f"workspace:{ws}",
            "t4": _iso_param(backend.name, base + timedelta(minutes=5)),
        },
    )
    v2 = backend.fetch_flagged_memory_bootstrap_version(workspace=ws, namespace=ns)
    assert v2 != v1

    recent = backend.fetch_recent_memories(limit=3, namespace=ns)
    assert len(recent) == 3
    assert all(row.get("uuid") != p_other for row in recent)

    # Session neighbors around eps[2] with window=1 returns eps[1] and eps[3] (excluding anchor eps[2]).
    neighbors = backend.get_session_episode_neighbors(
        sess, eps[2], window=1, namespace=ns
    )
    assert [row["uuid"] for row in neighbors] == [eps[1], eps[3]]

    # Window=2 with source filter ['chat'] excludes eps[4] (source='tool').
    chat_neighbors = backend.get_session_episode_neighbors(
        sess, eps[2], window=2, namespace=ns, sources=["chat"]
    )
    assert [row["uuid"] for row in chat_neighbors] == [eps[0], eps[1], eps[3]]

    # #1359: sealing precedes graph deletion. No tombstone properties are set.
    def seal(subject: str) -> None:
        matrix_store.execute(
            "CREATE (:ErasureMarker {namespace: $ns, subject_uuid: $subject})",
            {"ns": ns, "subject": subject},
        )

    recent_ids = {row["uuid"] for row in backend.fetch_recent_memories(limit=20, namespace=ns)}
    assert p_general in recent_ids
    seal(p_general)
    remaining = backend.fetch_flagged_memories(limit=10, workspace=ws, namespace=ns)
    assert {row["uuid"] for row in remaining} == {p_ws, second_ws}
    assert backend.fetch_flagged_pin_counts(workspace=ws, namespace=ns) == {f"workspace:{ws}": 2}
    assert backend.fetch_flagged_memory_bootstrap_version(workspace=ws, namespace=ns) != v2
    visible = backend.fetch_recent_memories(limit=20, namespace=ns)
    assert {row["uuid"] for row in visible} == recent_ids - {p_general}

    # Both sides must filter before LIMIT, allowing the next visible turns through.
    seal(eps[1])
    seal(eps[3])
    adjacent = backend.get_session_episode_neighbors(sess, eps[2], window=1, namespace=ns)
    assert [row["uuid"] for row in adjacent] == [eps[0], eps[4]]
    seal(eps[2])
    assert backend.get_session_episode_neighbors(sess, eps[2], window=1, namespace=ns) == []


# ---------------------------------------------------------------------------
# Group 3: Timeline Navigation & Subject Resolution
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_timeline_subject_page_anchor_and_facts_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(matrix_store)
    ns = f"ns-tl-{uuid4().hex[:8]}"
    other_ns = f"ns-tl-other-{uuid4().hex[:8]}"
    subj_uuid = f"subj-{uuid4().hex}"
    other_ent_uuid = f"ent-{uuid4().hex}"
    view_uuid = f"view-{uuid4().hex}"
    cand_uuid = f"cand-{uuid4().hex}"
    ep1, ep2, ep3, ep_other = (f"tlep-{i}-{uuid4().hex}" for i in range(4))
    base = datetime(2026, 6, 3, 8, 0, 0, tzinfo=UTC)

    ts1 = _ts_expr(backend.name, "t1")
    ts2 = _ts_expr(backend.name, "t2")
    ts3 = _ts_expr(backend.name, "t3")

    matrix_store.execute(
        f"""
        CREATE (s:Entity {{uuid: $s, name: 'Apollo Service', namespace: $ns, group_id: $ns,
                           scope: 'PERSISTENT', freshness: 'ACTIVE'}})
        CREATE (o:Entity {{uuid: $o, name: 'Postgres Cluster', namespace: $ns, group_id: $ns,
                           scope: 'PERSISTENT', freshness: 'ACTIVE'}})
        CREATE (:Entity {{uuid: $v, name: 'Apollo Service', namespace: $ns, group_id: $ns,
                          is_view: true, view_kind: 'summary'}})
        CREATE (:Entity {{uuid: $c, name: 'Apollo Service', namespace: $ns, group_id: $ns,
                          scope: 'CANDIDATE'}})
        CREATE (e1:Episodic {{uuid: $ep1, content: 'ep1', namespace: $ns, group_id: $ns,
                              scope: 'PERSISTENT', valid_at: {ts1}, created_at: {ts1}}})
        CREATE (e2:Episodic {{uuid: $ep2, content: 'ep2', namespace: $ns, group_id: $ns,
                              scope: 'PERSISTENT', valid_at: {ts2}, created_at: {ts2}}})
        CREATE (e3:Episodic {{uuid: $ep3, content: 'ep3', namespace: $ns, group_id: $ns,
                              scope: 'PERSISTENT', valid_at: {ts3}, created_at: {ts3}}})
        CREATE (:Episodic {{uuid: $q1, content: 'ep1', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', processing_state: 'READY',
                            resolved_episode_uuid: $ep1, created_at: {ts1}}})
        CREATE (:Episodic {{uuid: $q2, content: 'ep2', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', processing_state: 'READY',
                            resolved_episode_uuid: $ep2, created_at: {ts2}}})
        CREATE (:Episodic {{uuid: $q3, content: 'ep3', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', processing_state: 'READY',
                            resolved_episode_uuid: $ep3, created_at: {ts3}}})
        CREATE (:Episodic {{uuid: $epo, content: 'foreign', namespace: $other_ns, group_id: $other_ns,
                            scope: 'PERSISTENT', valid_at: {ts2}, created_at: {ts2}}})
        CREATE (e1)-[:MENTIONS]->(s)
        CREATE (e2)-[:MENTIONS]->(s)
        CREATE (e3)-[:MENTIONS]->(o)
        CREATE (s)-[:RELATES_TO {{uuid: $r1, fact: 'Apollo uses Postgres',
                                  episodes: [$ep1], namespace: $ns, group_id: $ns,
                                  valid_at: {ts1}}}]->(o)
        CREATE (s)-[:RELATES_TO {{uuid: $r2, fact: 'Pending rederive fact',
                                  episodes: [$ep1], namespace: $ns, group_id: $ns,
                                  rederive_pending: true, valid_at: {ts1}}}]->(o)
        """,
        {
            "ns": ns,
            "other_ns": other_ns,
            "s": subj_uuid,
            "o": other_ent_uuid,
            "v": view_uuid,
            "c": cand_uuid,
            "ep1": ep1,
            "ep2": ep2,
            "ep3": ep3,
            "q1": f"tlq1-{uuid4().hex}",
            "q2": f"tlq2-{uuid4().hex}",
            "q3": f"tlq3-{uuid4().hex}",
            "epo": ep_other,
            "r1": f"rel-{uuid4().hex}",
            "r2": f"rel-{uuid4().hex}",
            "t1": _iso_param(backend.name, base),
            "t2": _iso_param(backend.name, base + timedelta(hours=1)),
            "t3": _iso_param(backend.name, base + timedelta(hours=2)),
        },
    )

    # Subject resolution matches case-insensitively and excludes views & candidates.
    by_name = backend.resolve_timeline_subject(subject="apollo service", namespace=ns)
    assert [row["uuid"] for row in by_name] == [subj_uuid]
    by_uuid = backend.resolve_timeline_subject(subject=subj_uuid, namespace=ns)
    assert [row["uuid"] for row in by_uuid] == [subj_uuid]
    assert backend.resolve_timeline_subject(subject="apollo service", namespace=other_ns) == []

    # Full namespace timeline_page returns all 3 in-namespace episodes in order.
    page_all = backend.timeline_page(namespace=ns, limit=10)
    assert [row["uuid"] for row in page_all] == [ep1, ep2, ep3]

    # Subject-scoped timeline_page returns only episodes mentioning Apollo Service.
    page_subj = backend.timeline_page(namespace=ns, subject_uuid=subj_uuid, limit=10)
    assert [row["uuid"] for row in page_subj] == [ep1, ep2]

    # Window filter returns only ep2.
    page_win = backend.timeline_page(
        namespace=ns,
        window_from=_iso_param(backend.name, base + timedelta(minutes=30)),
        window_to=_iso_param(backend.name, base + timedelta(hours=1, minutes=30)),
        limit=10,
    )
    assert [row["uuid"] for row in page_win] == [ep2]

    # Anchor lookup respects namespace and subject.
    anchor = backend.timeline_anchor(uuid=ep2, namespace=ns, subject_uuid=subj_uuid)
    assert anchor is not None and anchor["uuid"] == ep2
    assert backend.timeline_anchor(uuid=ep3, namespace=ns, subject_uuid=subj_uuid) is None
    assert backend.timeline_anchor(uuid=ep2, namespace=other_ns) is None

    # Cursor pagination via `after` from anchor returns ep3.
    cursor = (str(anchor["valid_at"]), str(anchor["created_at"]), str(anchor["uuid"]))
    page_after = backend.timeline_page(namespace=ns, after=cursor, limit=10)
    assert [row["uuid"] for row in page_after] == [ep3]

    # timeline_facts includes active RELATES_TO fact and withholds rederive_pending fact.
    facts = backend.timeline_facts(episode_uuids=[ep1, ep2], namespace=ns)
    assert [f["fact"] for f in facts.get(ep1, [])] == ["Apollo uses Postgres"]
    assert facts.get(ep2, []) == []


# ---------------------------------------------------------------------------
# Group 4: Structure Scan, Project Binding, Anchoring, Dirty & Stale
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_structure_scan_binding_anchoring_dirty_and_stale_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
    tmp_path: Path,
) -> None:
    backend = build_graph_backend(matrix_store)
    proj_name = f"proj-{uuid4().hex[:8]}"
    orphan_name = f"orphan-{uuid4().hex[:8]}"
    ns = f"ns-str-{uuid4().hex[:8]}"
    proj_root = tmp_path / proj_name
    (proj_root / "src").mkdir(parents=True)
    (proj_root / "src" / "service.py").write_text(
        "def run_job():\n    return 42\n", encoding="utf-8"
    )

    project_id = f"pid-{uuid4().hex}"
    bindings = backend.project_identity_bindings()
    binding = bindings.bind_project_identity(
        project_id=project_id, root_path=str(proj_root)
    )
    assert isinstance(binding, BindingState)
    assert binding.state == "bound"
    assert binding.canonical_root_path == str(proj_root)
    assert backend.active_project_id_for_root(str(proj_root)) == project_id
    rb = backend.lookup_project_root_binding(str(proj_root))
    assert rb is not None and rb.project_id == project_id

    # Ordinary same-root re-bind must keep claim_generation stable on both engines.
    rebound = bindings.bind_project_identity(
        project_id=project_id, root_path=str(proj_root)
    )
    assert rebound.claim_generation == binding.claim_generation

    # A different project_id presenting the same bound root must fail with IdentityRootContested.
    with pytest.raises(IdentityRootContested):
        bindings.bind_project_identity(
            project_id=f"rival-{uuid4().hex}", root_path=str(proj_root)
        )

    # One project_id presented from two different roots must fail with IdentityBindingConflict.
    conflict_pid = f"conflict-{uuid4().hex}"
    root_a = tmp_path / f"root-a-{uuid4().hex[:6]}"
    root_b = tmp_path / f"root-b-{uuid4().hex[:6]}"
    root_a.mkdir()
    root_b.mkdir()
    bindings.bind_project_identity(
        project_id=conflict_pid,
        root_path=str(root_a),
        repository="https://example.invalid/orig.git",
    )
    with pytest.raises(IdentityBindingConflict):
        bindings.bind_project_identity(project_id=conflict_pid, root_path=str(root_b))
    with pytest.raises(IdentityBindingConflict):
        bindings.bind_project_identity(project_id=conflict_pid, root_path=str(root_a))

    # Failed transfer (conflicted target without resolve_conflict) must leave incumbent untouched.
    incumbent_root = tmp_path / f"incumbent-{uuid4().hex[:6]}"
    incumbent_root.mkdir()
    incumbent_pid = f"inc-{uuid4().hex}"
    bindings.bind_project_identity(project_id=incumbent_pid, root_path=str(incumbent_root))
    with pytest.raises(IdentityBindingConflict):
        bindings.bind_project_identity(
            project_id=conflict_pid,
            root_path=str(incumbent_root),
            rebind=True,
            resolve_conflict=False,
        )
    assert backend.active_project_id_for_root(str(incumbent_root)) == incumbent_pid

    # Conflict resolution via rebind=True, resolve_conflict=True preserves repository, clears
    # conflict metadata, records previous_root_path, and stamps publication_pending metadata.
    resolved_binding = bindings.bind_project_identity(
        project_id=conflict_pid,
        root_path=str(root_b),
        rebind=True,
        resolve_conflict=True,
        publication_pending=True,
        repository=None,
    )
    assert resolved_binding.state == "bound"
    assert resolved_binding.canonical_root_path == str(root_b)
    meta_rows = matrix_store.execute(
        """
        MATCH (p:ProjectIdentity {project_id: $pid})
        RETURN p.bound_repository AS repo,
               p.previous_root_path AS prev_root,
               p.conflicting_root_path AS c_root,
               p.conflicting_bound_host AS c_host,
               p.conflicted_at AS c_at,
               p.publication_pending AS pub_pending
        """,
        {"pid": conflict_pid},
    )
    assert meta_rows[0]["repo"] == "https://example.invalid/orig.git"
    assert meta_rows[0]["prev_root"] == str(root_a)
    assert meta_rows[0]["c_root"] is None
    assert meta_rows[0]["c_host"] is None
    assert meta_rows[0]["c_at"] is None
    assert meta_rows[0]["pub_pending"] is True

    # Failure-injection rollback: if the atomic transfer statement fails mid-execution
    # (e.g. a runtime error after superseding rivals), the incumbent must remain bound intact.
    if backend.name == "falkor":
        rb_root = tmp_path / f"rollback-{uuid4().hex[:6]}"
        rb_root.mkdir()
        rb_inc = f"rb-inc-{uuid4().hex}"
        rb_new = f"rb-new-{uuid4().hex}"
        bindings.bind_project_identity(project_id=rb_inc, root_path=str(rb_root))
        orig_execute = matrix_store.execute

        def _failing_transfer_execute(query: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
            if "o.state = 'superseded'" in query:
                # Inject a data-dependent runtime failure after the rival-supersede CALL block
                # (not constant-foldable at plan time) so FalkorDB must roll back the statement.
                bad_query = query.replace(
                    "RETURN retired, p.claim_generation AS claim_generation",
                    "WITH retired, p, "
                    "1 / CASE WHEN p.project_id = $project_id THEN 0 ELSE 1 END AS boom "
                    "RETURN retired, p.claim_generation AS claim_generation",
                )
                return orig_execute(bad_query, params, **kw)
            return orig_execute(query, params, **kw)

        matrix_store.execute = _failing_transfer_execute  # type: ignore[method-assign]
        try:
            with pytest.raises(Exception):
                bindings.bind_project_identity(
                    project_id=rb_new, root_path=str(rb_root), rebind=True
                )
        finally:
            matrix_store.execute = orig_execute  # type: ignore[method-assign]

        assert backend.active_project_id_for_root(str(rb_root)) == rb_inc
        rb_rows = matrix_store.execute(
            "MATCH (p:ProjectIdentity {project_id: $pid}) "
            "RETURN p.state AS state, p.root_key AS rk",
            {"pid": rb_inc},
        )
        assert rb_rows[0]["state"] == "bound"
        assert rb_rows[0]["rk"] == root_key_for(str(rb_root))

    # Transfer during an active structure writer must be refused and leave incumbent intact.
    xfer_root = tmp_path / f"xfer-{uuid4().hex[:6]}"
    xfer_root.mkdir()
    xfer_inc = f"xinc-{uuid4().hex}"
    xfer_new = f"xnew-{uuid4().hex}"
    xfer_inc_state = bindings.bind_project_identity(
        project_id=xfer_inc, root_path=str(xfer_root)
    )
    xfer_claim = IdentityClaim(
        project_id=xfer_inc,
        root_key=root_key_for(str(xfer_root)),
        generation=xfer_inc_state.claim_generation,
        host=binding_host(),
    )
    writer_handle = admit_structure_writer(
        matrix_store, label="active-xfer-test", claim=xfer_claim
    )
    try:
        with pytest.raises(IdentityRootContested):
            bindings.bind_project_identity(
                project_id=xfer_new, root_path=str(xfer_root), rebind=True
            )
        assert backend.active_project_id_for_root(str(xfer_root)) == xfer_inc
    finally:
        release_structure_writer(matrix_store, writer_handle)

    # Once the writer releases, the transfer succeeds and supersedes the incumbent.
    xfer_done = bindings.bind_project_identity(
        project_id=xfer_new, root_path=str(xfer_root), rebind=True
    )
    assert xfer_done.project_id == xfer_new
    assert backend.active_project_id_for_root(str(xfer_root)) == xfer_new
    sup_rows = matrix_store.execute(
        "MATCH (p:ProjectIdentity {project_id: $pid}) "
        "RETURN p.state AS state, p.root_key AS rk, p.superseded_by AS by_id",
        {"pid": xfer_inc},
    )
    assert sup_rows[0]["state"] == "superseded"
    assert sup_rows[0]["rk"] is None
    assert sup_rows[0]["by_id"] == xfer_new

    # Concurrent competing transfers on the same root must leave exactly one active bound winner.
    race_root = tmp_path / f"race-{uuid4().hex[:6]}"
    race_root.mkdir()
    race_a, race_b = f"race-a-{uuid4().hex}", f"race-b-{uuid4().hex}"

    def _run_transfer(pid: str) -> str:
        try:
            bindings.bind_project_identity(
                project_id=pid, root_path=str(race_root), rebind=True
            )
            return "ok"
        except (IdentityRootContested, TransientError):
            return "contested"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(_run_transfer, race_a)
        f_b = pool.submit(_run_transfer, race_b)
        outcomes = [f_a.result(), f_b.result()]
    assert "ok" in outcomes
    race_rows = matrix_store.execute(
        "MATCH (p:ProjectIdentity) WHERE p.project_id IN $pids "
        "RETURN p.project_id AS pid, p.state AS state, p.root_key AS rk",
        {"pids": [race_a, race_b]},
    )
    bound_winners = [r for r in race_rows if r["state"] == "bound"]
    assert len(bound_winners) == 1
    assert backend.active_project_id_for_root(str(race_root)) == bound_winners[0]["pid"]
    for loser in [r for r in race_rows if r["state"] != "bound"]:
        assert loser["state"] == "superseded"
        assert loser["rk"] is None

    # Deterministic cross-root concurrency: Identity B owns root X; Transfer A discovers B as a
    # rival for root X, then B transfers itself to root Y before A's atomic statement executes.
    # Transfer A must NOT supersede B (which now owns root Y).
    if backend.name == "falkor":
        x_root = tmp_path / f"cross-x-{uuid4().hex[:6]}"
        y_root = tmp_path / f"cross-y-{uuid4().hex[:6]}"
        x_root.mkdir()
        y_root.mkdir()
        pid_a, pid_b = f"cross-a-{uuid4().hex}", f"cross-b-{uuid4().hex}"
        bindings.bind_project_identity(project_id=pid_b, root_path=str(x_root))
        orig_exec_cross = matrix_store.execute
        moved_b = False

        def _interleave_b_move(query: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
            nonlocal moved_b
            if not moved_b and "o.state = 'superseded'" in query and params and params.get("project_id") == pid_a:
                moved_b = True
                # Simulate B moving itself from root X to root Y after A discovered B as a rival.
                orig_exec_cross(
                    "MATCH (b:ProjectIdentity {project_id: $pid_b}) "
                    "SET b.canonical_root_path = $y_root, b.root_path = $y_root, "
                    "b.root_key = $y_key, b.claim_generation = coalesce(b.claim_generation, 0) + 1",
                    {"pid_b": pid_b, "y_root": str(y_root), "y_key": root_key_for(str(y_root))},
                )
            return orig_exec_cross(query, params, **kw)

        matrix_store.execute = _interleave_b_move  # type: ignore[method-assign]
        try:
            bindings.bind_project_identity(project_id=pid_a, root_path=str(x_root), rebind=True)
        finally:
            matrix_store.execute = orig_exec_cross  # type: ignore[method-assign]

        assert moved_b is True
        assert backend.active_project_id_for_root(str(x_root)) == pid_a
        assert backend.active_project_id_for_root(str(y_root)) == pid_b
        b_rows = matrix_store.execute(
            "MATCH (b:ProjectIdentity {project_id: $pid_b}) "
            "RETURN b.state AS state, b.root_key AS rk",
            {"pid_b": pid_b},
        )
        assert b_rows[0]["state"] == "bound"
        assert b_rows[0]["rk"] == root_key_for(str(y_root))

    # Legacy Falkor-format ProjectIdentity records (root_path only, no canonical_root_path)
    # must reject a mismatched directory and preserve claim_generation when stamped on match.
    if backend.name == "falkor":
        leg_dir_1 = tmp_path / f"legacy-1-{uuid4().hex[:6]}"
        leg_dir_2 = tmp_path / f"legacy-2-{uuid4().hex[:6]}"
        leg_dir_1.mkdir()
        leg_dir_2.mkdir()
        leg_conflict_pid = f"leg-conf-{uuid4().hex}"
        leg_ok_pid = f"leg-ok-{uuid4().hex}"
        matrix_store.execute(
            """
            CREATE (:ProjectIdentity {project_id: $p1, root_path: $r1, claim_generation: 3})
            CREATE (:ProjectIdentity {project_id: $p2, root_path: $r2, claim_generation: 5})
            """,
            {"p1": leg_conflict_pid, "r1": str(leg_dir_1), "p2": leg_ok_pid, "r2": str(leg_dir_2)},
        )
        with pytest.raises(IdentityBindingConflict):
            bindings.bind_project_identity(project_id=leg_conflict_pid, root_path=str(leg_dir_2))
        leg_stamped = bindings.bind_project_identity(
            project_id=leg_ok_pid, root_path=str(leg_dir_2)
        )
        assert leg_stamped.claim_generation == 5
        assert backend.active_project_id_for_root(str(leg_dir_2)) == leg_ok_pid

    # A legacy ProjectIdentity with bound_host IS NULL is ignored by root lookups and must not
    # block a new project_id from binding that root (Neo4j bound_host = $host rule).
    null_host_dir = tmp_path / f"legacy-null-host-{uuid4().hex[:6]}"
    null_host_dir.mkdir()
    null_host_old_pid = f"nh-old-{uuid4().hex}"
    null_host_new_pid = f"nh-new-{uuid4().hex}"
    matrix_store.execute(
        "CREATE (:ProjectIdentity {project_id: $pid, root_path: $rp, "
        "canonical_root_path: $rp, root_key: $rk, state: 'bound', claim_generation: 1})",
        {
            "pid": null_host_old_pid,
            "rp": str(null_host_dir),
            "rk": root_key_for(str(null_host_dir)),
        },
    )
    assert backend.active_project_id_for_root(str(null_host_dir)) is None
    assert backend.lookup_project_root_binding(str(null_host_dir)) is None
    nh_bound = bindings.bind_project_identity(
        project_id=null_host_new_pid, root_path=str(null_host_dir)
    )
    assert nh_bound.project_id == null_host_new_pid
    assert backend.active_project_id_for_root(str(null_host_dir)) == null_host_new_pid

    claim = IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(str(proj_root)),
        generation=binding.claim_generation,
        host=binding_host(),
    )

    scan = ProjectScanner().scan(str(proj_root), name=proj_name)

    # Refusal 1: write_project_structure without project_id must raise ValueError.
    scan.project_id = None
    with pytest.raises(ValueError, match="structure_project_id"):
        backend.write_project_structure(scan, session_id="s1", user_id="u1")

    # Refusal 2: write_project_structure without scan_generation must raise StaleStructureScan.
    scan.project_id = project_id
    scan.identity_generation = binding.claim_generation
    scan.scan_generation = None
    with pytest.raises(StaleStructureScan):
        backend.write_project_structure(scan, session_id="s1", user_id="u1")

    # Valid scan generation -> write succeeds.
    gen1 = backend.begin_structure_scan(claim)
    scan.scan_generation = gen1
    counts = backend.write_project_structure(scan, session_id="s1", user_id="u1")
    assert counts.get("entities", 0) >= 1
    assert counts.get("edges", 0) >= 1

    # write_document writes an additional structural document under the same binding.
    backend.write_document(
        str(proj_root / "README.md"),
        "# Service\nRuns jobs.\n",
        project=proj_name,
        structure_path="README.md",
        project_id=project_id,
        identity_generation=binding.claim_generation,
        identity_root=str(proj_root),
        session_id="s1",
        user_id="u1",
        document_type="readme",
    )

    # refresh_indexed_binding succeeds for matching fingerprint + current generation
    # and refuses a stale generation (or mismatched fingerprint).
    assert (
        backend.refresh_indexed_binding(
            proj_name,
            scan.scan_fingerprint,
            "abc1234",
            "https://example.invalid/repo.git",
            False,
            claim=claim,
            scan_generation=gen1,
        )
        is True
    )
    gen2 = backend.begin_structure_scan(claim)
    assert gen2 > gen1
    with pytest.raises(StaleStructureScan):
        backend.refresh_indexed_binding(
            proj_name,
            scan.scan_fingerprint,
            "deadbeef",
            "https://example.invalid/repo.git",
            False,
            claim=claim,
            scan_generation=gen1,
        )

    # Project listing & orphan detection.
    matrix_store.execute(
        "CREATE (:Entity {uuid: $u, structure_project: $op, structure_role: 'file', "
        "structure_path: 'orphan.py', name: 'orphan.py'})",
        {"u": f"orph-{uuid4().hex}", "op": orphan_name},
    )
    assert backend.get_project_root_path(proj_name) is not None
    listed = {p["name"] for p in backend.list_structure_projects()}
    assert proj_name in listed
    orphans = {o["name"] for o in backend.list_orphan_structure_projects()}
    assert orphan_name in orphans

    # Structural resolution, anchoring, cross-linked semantic entities, dirty & stale.
    resolved = backend.resolve_structural_entities(proj_name, ["src/service.py"])
    assert len(resolved) == 1
    file_uuid = str(resolved[0]["uuid"])

    mem_uuid = f"mem-{uuid4().hex}"
    view_uuid = f"vw-{uuid4().hex}"
    matrix_store.execute(
        """
        CREATE (:Entity {uuid: $m, name: 'Run Job Note', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', freshness: 'ACTIVE'})
        CREATE (:Entity {uuid: $v, name: 'Run Job Note', namespace: $ns, group_id: $ns,
                          is_view: true, view_kind: 'summary'})
        """,
        {"m": mem_uuid, "v": view_uuid, "ns": ns},
    )
    assert backend.create_anchor_edges(mem_uuid, [file_uuid]) == 1
    assert backend.find_cross_linked_semantic_entities([file_uuid]) == [mem_uuid]

    # Normalized name lookup finds the real entity and excludes the view.
    looked_up = backend.lookup_entities_by_normalized_names(ns, ["run job note"])
    assert looked_up == [{"uuid": mem_uuid, "name": "Run Job Note"}]

    # Marking dirty + unknown-project dirtying + stale anchored memory detection.
    now_iso = _iso_param(backend.name, datetime(2026, 6, 4, 9, 0, 0, tzinfo=UTC))
    dirty_n = backend.mark_structure_files_dirty(
        ["src/service.py"], proj_name, "edit", "hash1", now_iso, "pytest"
    )
    assert dirty_n == 1

    known, unknown_n, matched_proj = backend.mark_structure_files_dirty_unknown_project_detail(
        ["src/service.py"], f"unknown-{uuid4().hex[:6]}", "edit", "hash2", now_iso, "pytest"
    )
    assert known is False
    assert unknown_n == 1
    assert matched_proj == proj_name

    # Unscoped (project=None) ambiguous path present in two projects marks nothing on both engines.
    other_proj = f"other-proj-{uuid4().hex[:6]}"
    shared_path = f"shared-{uuid4().hex[:6]}.md"
    matrix_store.execute(
        """
        CREATE (:Entity {uuid: $u1, structure_role: 'file', structure_project: $p1,
                          structure_path: $path, name: 'shared1'})
        CREATE (:Entity {uuid: $u2, structure_role: 'file', structure_project: $p2,
                          structure_path: $path, name: 'shared2'})
        """,
        {"u1": f"sf1-{uuid4().hex}", "u2": f"sf2-{uuid4().hex}",
         "p1": proj_name, "p2": other_proj, "path": shared_path},
    )
    assert backend.mark_structure_files_dirty(
        [shared_path], None, "edit", "hash3", now_iso, "pytest"
    ) == 0

    alias = f"alias-{uuid4().hex[:6]}"
    assert backend.mark_structure_files_dirty_unknown_project_detail(
        [shared_path], alias, "edit", "ambiguous", now_iso, "pytest"
    ) == (False, 0, None)
    assert backend.mark_structure_files_dirty_unknown_project_detail(
        [f"absent-{uuid4().hex}.py"], alias, "edit", "absent", now_iso, "pytest"
    ) == (False, 0, None)
    assert backend.mark_structure_files_dirty_unknown_project_detail(
        ["src/service.py"], other_proj, "edit", "refused", now_iso, "pytest"
    ) == (True, 0, None)
    assert matrix_store.execute(
        "MATCH (f:Entity {structure_role: 'file', structure_path: $path}) "
        "WHERE f.structure_dirty = true RETURN count(f) AS dirty",
        {"path": shared_path},
    )[0]["dirty"] == 0
    assert matrix_store.execute(
        "MATCH (f:Entity {uuid: $uuid}) RETURN f.last_event_after_hash AS hash",
        {"uuid": file_uuid},
    )[0]["hash"] == "hash2"

    dirty_rows = backend.list_dirty_files(project=proj_name)
    assert [row["path"] for row in dirty_rows] == ["src/service.py"]

    stale = backend.stale_anchored_memories(project=proj_name, namespace=ns)
    assert [row["memory_uuid"] for row in stale] == [mem_uuid]


# ---------------------------------------------------------------------------
# Group 5: Recall Candidates, Vectors, Fact Edges, Provenance & Receipts
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_recall_vectors_facts_provenance_and_receipts_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(matrix_store)
    ns = f"ns-rec-{uuid4().hex[:8]}"
    other_ns = f"ns-rec-other-{uuid4().hex[:8]}"
    ep_near, ep_far, ep_ret, ep_other, ep_queue, ep_mixed, ep_q_ret_twin, ep_ret_twin = (
        f"vep-{i}-{uuid4().hex}" for i in range(8)
    )
    ent_a, ent_b, struct_f = (f"ent-{i}-{uuid4().hex}" for i in range(3))
    a_live, a_sup, a_pend, a_mixed = (f"asrt-{i}-{uuid4().hex}" for i in range(4))
    ev_uuid = f"ev-{uuid4().hex}"
    wa_uuid = f"wa-{uuid4().hex}"
    now = datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC)
    ts = _ts_expr(backend.name, "now")
    # TypedAssertion.name_embedding is stored as Vectorf32 on Falkor; Episodic.content_embedding
    # is stored as a plain List on both Neo4j and Falkor (see episode_lifecycle.py).
    v1 = _vec_expr(backend.name, "v_near")
    v3 = _vec_expr(backend.name, "v_mixed")

    matrix_store.execute(
        f"""
        CREATE (q:Episodic {{uuid: $epq, content: 'queued near', source: 'chat',
                             namespace: $ns, group_id: $ns, scope: 'SESSION',
                             processing_state: 'READY', resolved_episode_uuid: $ep1,
                             content_embedding: $v_near, content_embedding_model: 'test-emb',
                             created_at: {ts}}})
        CREATE (e1:Episodic {{uuid: $ep1, content: 'graphiti twin', source: 'chat',
                              namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                              processing_state: 'READY',
                              created_at: {ts}, valid_at: {ts}}})
        CREATE (e2:Episodic {{uuid: $ep2, content: 'far match', source: 'chat',
                              namespace: $ns, group_id: $ns, scope: 'SESSION',
                              processing_state: 'READY',
                              content_embedding: $v_far, content_embedding_model: 'test-emb',
                              created_at: {ts}}})
        CREATE (:Episodic {{uuid: $epr, content: 'retired match', source: 'chat',
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY', memory_retired: true,
                            content_embedding: $v_near, content_embedding_model: 'test-emb',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $epq_rt, content: 'retired twin queue', source: 'chat',
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY', memory_retired: false,
                            resolved_episode_uuid: $ep_rt,
                            content_embedding: $v_near, content_embedding_model: 'test-emb',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $ep_rt, content: 'retired graphiti twin', source: 'chat',
                            namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                            processing_state: 'READY', memory_retired: true,
                            created_at: {ts}, valid_at: {ts}}})
        CREATE (:Episodic {{uuid: $epmix, content: 'mixed dim', source: 'chat',
                            namespace: $ns, group_id: $ns, scope: 'SESSION',
                            processing_state: 'READY',
                            content_embedding: $v_mixed, content_embedding_model: 'test-emb',
                            created_at: {ts}}})
        CREATE (:Episodic {{uuid: $epo, content: 'foreign match', source: 'chat',
                            namespace: $other_ns, group_id: $other_ns, scope: 'SESSION',
                            processing_state: 'READY',
                            content_embedding: $v_near, content_embedding_model: 'test-emb',
                            created_at: {ts}}})
        CREATE (a:Entity {{uuid: $ea, name: 'Router', summary: 'edge router',
                           is_artifact: true, artifact_id: $ea,
                           namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                           freshness: 'ACTIVE', created_at: {ts}}})
        CREATE (b:Entity {{uuid: $eb, name: 'Gateway', summary: 'api gateway',
                           namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                           freshness: 'ACTIVE', created_at: {ts}}})
        CREATE (st:Entity {{uuid: $st, name: 'router.py', structure_role: 'file',
                            structure_project: 'net', structure_path: 'src/router.py'}})
        CREATE (ev:Evidence {{uuid: $ev, artifact_id: $ea, kind: 'doc', ref: 'docs/net.md'}})
        CREATE (wa:WorkArtifact {{artifact_uuid: $wa, namespace: $ns, status: 'active',
                                  artifact_type: 'plan'}})
        CREATE (e1)-[:MENTIONS]->(a)
        CREATE (a)-[:SUPPORTED_BY]->(ev)
        CREATE (a)-[:ANCHORED_TO]->(st)
        CREATE (wa)-[:ABOUT]->(a)
        CREATE (a)-[:RELATES_TO {{uuid: $rel, fact: 'Router forwards to Gateway',
                                  namespace: $ns, group_id: $ns,
                                  valid_at: {ts}, created_at: {ts}}}]->(b)
        CREATE (:TypedAssertion {{assertion_id: $al, stated_span: 'Router runs v2',
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'version', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns, evidence_tier: 'direct',
                                  operation: 'set', value: 'v2', valid_at: {ts},
                                  name_embedding: {v1}}})
        CREATE (:TypedAssertion {{assertion_id: $asup, stated_span: 'Router ran v1',
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'version', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns, evidence_tier: 'direct',
                                  operation: 'set', value: 'v1', valid_at: {ts},
                                  superseded: true, name_embedding: {v1}}})
        CREATE (:TypedAssertion {{assertion_id: $apend, stated_span: 'Router pending',
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'version', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns, evidence_tier: 'direct',
                                  operation: 'set', value: 'v3', valid_at: {ts},
                                  binding_pending: true, name_embedding: {v1}}})
        CREATE (:TypedAssertion {{assertion_id: $amix, stated_span: 'Router stale dim',
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'version', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns, evidence_tier: 'direct',
                                  operation: 'set', value: 'v0', valid_at: {ts},
                                  name_embedding: {v3}}})
        """,
        {
            "ns": ns,
            "other_ns": other_ns,
            "epq": ep_queue,
            "ep1": ep_near,
            "ep2": ep_far,
            "epr": ep_ret,
            "epq_rt": ep_q_ret_twin,
            "ep_rt": ep_ret_twin,
            "epmix": ep_mixed,
            "epo": ep_other,
            "ea": ent_a,
            "eb": ent_b,
            "st": struct_f,
            "ev": ev_uuid,
            "wa": wa_uuid,
            "rel": f"rel-{uuid4().hex}",
            "al": a_live,
            "asup": a_sup,
            "apend": a_pend,
            "amix": a_mixed,
            "now": _iso_param(backend.name, now),
            "v_near": [1.0, 0.0],
            "v_far": [0.0, 1.0],
            "v_mixed": [1.0, 0.0, 0.0],
        },
    )

    # Episode vector search: excludes retired, mixed-dimension, and foreign namespace by default.
    hits = backend.search_episode_embeddings(
        [1.0, 0.0], limit=5, namespace=ns, model="test-emb"
    )
    assert ep_mixed not in {row["uuid"] for row in hits}
    assert ep_ret not in {row["uuid"] for row in hits}
    assert ep_other not in {row["uuid"] for row in hits}
    assert hits[-1]["uuid"] == ep_far
    assert ep_queue in {row["uuid"] for row in hits[:2]}

    # include_retired=True surfaces retired rows AND labels a queue episode whose resolved twin
    # is retired as memory_retired=True on both engines.
    hits_with_retired = backend.search_episode_embeddings(
        [1.0, 0.0], limit=10, namespace=ns, model="test-emb", include_retired=True
    )
    by_uuid = {row["uuid"]: row for row in hits_with_retired}
    assert {ep_queue, ep_far, ep_ret, ep_q_ret_twin}.issubset(by_uuid)
    assert ep_mixed not in by_uuid
    assert by_uuid[ep_q_ret_twin]["memory_retired"] is True
    assert by_uuid[ep_queue]["memory_retired"] is False

    # resolved_only + subject_uuid exercises the resolved-episode join on both engines.
    hits_resolved = backend.search_episode_embeddings(
        [1.0, 0.0], limit=5, namespace=ns, model="test-emb",
        resolved_only=True, subject_uuid=ent_a,
    )
    assert [row["uuid"] for row in hits_resolved] == [ep_queue]

    # Assertion vector search & metadata hydration exclude superseded & binding_pending.
    assertion_hits = backend.search_assertion_embeddings(
        [1.0, 0.0], limit=10, namespaces=[ns]
    )
    assert [row["assertion_id"] for row in assertion_hits] == [a_live]

    assertion_meta = backend.fetch_assertion_candidate_metadata([a_live, a_sup, a_pend])
    assert [row["assertion_id"] for row in assertion_meta] == [a_live]
    assert assertion_meta[0]["value"] == "v2"

    # Candidate metadata, temporal facts, fact edges, candidate provenance, result provenance, receipts.
    meta = backend.fetch_candidate_metadata([ent_a])
    assert len(meta) == 1 and meta[0]["uuid"] == ent_a

    tfacts = backend.fetch_temporal_facts([ent_a], namespace=ns)
    assert len(tfacts) == 1
    assert tfacts[0]["node_uuid"] == ent_a

    fedges = backend.fetch_candidate_fact_edges([ent_a])
    assert any(row.get("fact_text") == "Router forwards to Gateway" for row in fedges)

    cprov = backend.fetch_candidate_provenance([ent_a])
    assert len(cprov) == 1
    assert cprov[0]["uuid"] == ent_a
    assert cprov[0]["evidence_node_kinds"] == ["doc"]
    assert cprov[0]["anchor_projects"] == ["net"]
    assert cprov[0]["anchor_paths"] == ["src/router.py"]
    assert cprov[0]["episode_sources"] == ["chat"]
    assert cprov[0]["work_artifacts"] == [
        {"status": "active", "artifact_type": "plan", "superseded_by": None}
    ]
    assert cprov[0]["fact_temporal"]["active"] == 1

    rprov = backend.fetch_result_provenance([ent_a], ns)
    assert len(rprov) == 1 and rprov[0]["uuid"] == ent_a

    receipts = backend.fetch_node_receipts(ent_a)
    assert receipts is not None
    assert receipts["uuid"] == ent_a
    assert receipts["anchor_paths"] == ["src/router.py"]
    assert receipts["evidence"] == [{"kind": "doc", "ref": "docs/net.md"}]
    assert len(receipts["episodes"]) == 1
    assert receipts["episodes"][0]["uuid"] == ep_near
    assert receipts["episodes"][0]["episode_id"] == ep_queue

    # Mixed-dimension assertion fallback paging (>256 candidates so fallback pages at least twice).
    # Place the highest-scoring rows at the end of the 265-row set so page 2 wins top-k.
    ns_page = f"ns-page-{uuid4().hex[:8]}"
    total_rows = 265
    paged_rows = []
    for idx in range(total_rows):
        # Angle monotonically decreases toward 0 so later rows have strictly higher cosine to [1, 0].
        theta = (math.pi / 2.0) * (1.0 - (idx + 1) / (total_rows + 1))
        paged_rows.append(
            {
                "aid": f"pg-{idx:03d}-{uuid4().hex[:6]}",
                "span": f"row {idx}",
                "emb": [math.cos(theta), math.sin(theta)],
            }
        )
    vec_row_expr = "vecf32(r.emb)" if backend.name == "falkor" else "r.emb"
    matrix_store.execute(
        f"""
        UNWIND $rows AS r
        CREATE (:TypedAssertion {{assertion_id: r.aid, stated_span: r.span,
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'rank', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns_page, evidence_tier: 'direct',
                                  operation: 'set', value: r.span, valid_at: {ts},
                                  name_embedding: {vec_row_expr}}})
        """,
        {"rows": paged_rows, "ea": ent_a, "ns_page": ns_page, "now": _iso_param(backend.name, now)},
    )
    matrix_store.execute(
        f"""
        CREATE (:TypedAssertion {{assertion_id: $amix, stated_span: 'mixed dim',
                                  subject_uuid: $ea, subject_display: 'Router',
                                  attribute: 'rank', scope: 'current', value_kind: 'string',
                                  unit: '', namespace: $ns_page, evidence_tier: 'direct',
                                  operation: 'set', value: 'bad', valid_at: {ts},
                                  name_embedding: {v3}}})
        """,
        {
            "amix": f"pg-mix-{uuid4().hex[:6]}",
            "ea": ent_a,
            "ns_page": ns_page,
            "now": _iso_param(backend.name, now),
            "v_mixed": [1.0, 0.0, 0.0],
        },
    )
    paged_hits = backend.search_assertion_embeddings([1.0, 0.0], limit=5, namespaces=[ns_page])
    expected_top5 = [row["aid"] for row in reversed(paged_rows[-5:])]
    assert [row["assertion_id"] for row in paged_hits] == expected_top5


@pytest.mark.online
def test_candidate_provenance_legacy_projection_sources_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    """#1385: legacy projections resolve their turn's source_kind into episode_sources."""
    backend = build_graph_backend(matrix_store)
    ns = f"ns-prov-{uuid4().hex[:8]}"
    quoted_turn, genuine_turn = (f"turn-{uuid4().hex}" for _ in range(2))
    direct_ep, twin_ep, genuine_ep = (f"pep-{i}-{uuid4().hex}" for i in range(3))
    ent_direct, ent_twin, ent_genuine, ent_empty = (f"pent-{i}-{uuid4().hex}" for i in range(4))
    now = datetime(2026, 6, 5, 15, 0, 0, tzinfo=UTC)
    ts = _ts_expr(backend.name, "now")

    matrix_store.execute(
        f"""
        CREATE (:TurnEvidence {{turn_id: $quoted_turn, namespace: $ns, role: 'user',
                                declarant: 'user', source_kind: ' Agent-Quoted ',
                                text: 'quoted words', created_at: {ts}}})
        CREATE (:TurnEvidence {{turn_id: $genuine_turn, namespace: $ns, role: 'user',
                                declarant: 'user', source_kind: 'claude_code_hook',
                                text: 'genuine words', created_at: {ts}}})
        CREATE (d:Episodic {{uuid: $direct_ep, content: 'quoted words', source: 'user',
                             namespace: $ns, group_id: $ns, scope: 'SESSION',
                             processing_state: 'READY', evidence_projection_of: $quoted_turn,
                             resolved_episode_uuid: $twin_ep, created_at: {ts}}})
        CREATE (t:Episodic {{uuid: $twin_ep, content: 'quoted words', source: 'user',
                             namespace: $ns, group_id: $ns, scope: 'PERSISTENT',
                             processing_state: 'READY',
                             created_at: {ts}, valid_at: {ts}}})
        CREATE (g:Episodic {{uuid: $genuine_ep, content: 'genuine words', source: 'user',
                             namespace: $ns, group_id: $ns, scope: 'SESSION',
                             processing_state: 'READY', evidence_projection_of: $genuine_turn,
                             created_at: {ts}}})
        CREATE (ed:Entity {{uuid: $ent_direct, name: 'Direct Entity', namespace: $ns,
                            group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE',
                            created_at: {ts}}})
        CREATE (et:Entity {{uuid: $ent_twin, name: 'Twin Entity', namespace: $ns,
                            group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE',
                            created_at: {ts}}})
        CREATE (eg:Entity {{uuid: $ent_genuine, name: 'Genuine Entity', namespace: $ns,
                            group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE',
                            created_at: {ts}}})
        CREATE (:Entity {{uuid: $ent_empty, name: 'Episode Free Entity', namespace: $ns,
                          group_id: $ns, scope: 'PERSISTENT', freshness: 'ACTIVE',
                          created_at: {ts}}})
        CREATE (d)-[:MENTIONS]->(ed)
        CREATE (t)-[:MENTIONS]->(et)
        CREATE (g)-[:MENTIONS]->(eg)
        """,
        {
            "ns": ns,
            "quoted_turn": quoted_turn,
            "genuine_turn": genuine_turn,
            "direct_ep": direct_ep,
            "twin_ep": twin_ep,
            "genuine_ep": genuine_ep,
            "ent_direct": ent_direct,
            "ent_twin": ent_twin,
            "ent_genuine": ent_genuine,
            "ent_empty": ent_empty,
            "now": _iso_param(backend.name, now),
        },
    )
    rows = backend.fetch_candidate_provenance([ent_direct, ent_twin, ent_genuine, ent_empty])
    by_uuid = {str(row["uuid"]): row for row in rows}
    assert set(by_uuid) == {ent_direct, ent_twin, ent_genuine, ent_empty}
    assert by_uuid[ent_direct]["episode_sources"] == ["agent_quoted"]
    assert by_uuid[ent_twin]["episode_sources"] == ["agent_quoted"]
    assert by_uuid[ent_genuine]["episode_sources"] == ["user"]
    assert by_uuid[ent_empty]["episode_sources"] == []


# ---------------------------------------------------------------------------
# Group 6: Publish/Gate Fences, Coverage, Maintenance & Derived Rederive
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_publish_fence_coverage_maintenance_and_rederive_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(matrix_store)
    ns = f"ns-ops-{uuid4().hex[:8]}"
    other_ns = f"ns-ops-other-{uuid4().hex[:8]}"
    q_uuid = f"q-{uuid4().hex}"
    twin_uuid = f"twin-{uuid4().hex}"
    q_linked = f"ql-{uuid4().hex}"
    twin_linked = f"tl-{uuid4().hex}"
    erased_twin = f"et-{uuid4().hex}"
    worker_id = f"worker-{uuid4().hex[:6]}"
    claim_dt = datetime.now(UTC).replace(microsecond=0)
    old_dt = claim_dt - timedelta(days=365)

    ts_claim = _ts_expr(backend.name, "claim_ts")
    ts_old = _ts_expr(backend.name, "old_ts")
    ts_later = _ts_expr(backend.name, "later_ts")

    matrix_store.execute(
        f"""
        CREATE (:Episodic {{uuid: $q, content: 'queued', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', processing_state: 'ENRICHING',
                            processing_owner: $owner, processing_started_at: {ts_claim},
                            reserved_twin_uuids: [$twin], created_at: {ts_claim}}})
        CREATE (:Episodic {{uuid: $ql, content: 'linked', namespace: $ns, group_id: $ns,
                            scope: 'SESSION', processing_state: 'READY',
                            resolved_episode_uuid: $tl, created_at: {ts_claim}}})
        CREATE (:Episodic {{uuid: $tl, content: 'linked', namespace: $ns, group_id: $ns,
                            scope: 'PERSISTENT',
                            ingest_graphiti_receipt_version: 'v-test',
                            ingest_graphiti_publish_seq: 1,
                            created_at: {ts_claim}}})
        CREATE (:Episodic {{uuid: $et, content: 'erased', namespace: $ns, group_id: $ns,
                            processing_substage: 'deleted_by_user', created_at: {ts_claim}}})
        """,
        {
            "ns": ns,
            "q": q_uuid,
            "twin": twin_uuid,
            "owner": worker_id,
            "ql": q_linked,
            "tl": twin_linked,
            "et": erased_twin,
            "claim_ts": _iso_param(backend.name, claim_dt),
        },
    )

    # 6a. Publish/gate fence: valid claim succeeds, wrong owner & bumped epoch fail closed.
    gate = backend.read_gate_fence(ns)
    assert isinstance(gate, GateFence)
    claim_instant = _ts(backend.name, claim_dt)
    claim = ClaimFence(
        q_uuid=q_uuid,
        worker_id=worker_id,
        claim_started_at=claim_instant,
        namespace_key=ns,
        reserved_twin_uuid=twin_uuid,
    )
    backend.check_publish_fence(claim, gate)

    ran: list[str] = []
    result = backend.run_publish_fenced(claim, gate, lambda _tx: (ran.append("ok"), "done")[1])
    assert result == "done" and ran == ["ok"]

    bad_owner_claim = ClaimFence(
        q_uuid=q_uuid,
        worker_id="other-worker",
        claim_started_at=claim_instant,
        namespace_key=ns,
        reserved_twin_uuid=twin_uuid,
    )
    with pytest.raises(FenceLost):
        backend.check_publish_fence(bad_owner_claim, gate)

    callback_called = False

    def _should_not_run(_tx: Any) -> str:
        nonlocal callback_called
        callback_called = True
        return "nope"

    with pytest.raises(FenceLost):
        backend.run_publish_fenced(bad_owner_claim, gate, _should_not_run)
    assert callback_called is False

    # Requeue: wrong owner refused (False); valid owner requeues back to PENDING (True).
    assert backend.requeue_fenced(bad_owner_claim, "wrong_owner") is False
    assert backend.requeue_fenced(claim, "fence_lost_test") is True
    state_rows = matrix_store.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN q.processing_state AS state",
        {"q": q_uuid},
    )
    assert state_rows[0]["state"] == "PENDING"

    # 6b. Replay link state & erased twin count.
    assert backend.replay_queue_link_state(q_uuid) is None
    assert backend.replay_queue_link_state(q_linked) == "READY"
    assert backend.count_replay_erased_twins(ns) == 1

    # 6c. Graphiti coverage (normal + active erasure withholding).
    cov = backend.read_graphiti_coverage([ns], declared_version="v-test")
    assert cov is not None
    assert cov.basis == "observed_snapshot"
    assert cov.expected == 2
    assert sum(cov.outcomes.values()) == 2

    # Active erasure on fence withholds coverage identically on both engines.
    matrix_store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1, "
        "f.erasing_ops = ['op-active']",
        {"ns": ns},
    )
    cov_withheld = backend.read_graphiti_coverage([ns], declared_version="v-test")
    assert cov_withheld is None
    matrix_store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.erasing_ops = []",
        {"ns": ns},
    )

    # 6d. Secret scan page, extraction candidate names, artifact source owner, merge survivors,
    #     nominate_retire_candidates, and derived rederive queue/load.
    ent_a = f"a-ent-{uuid4().hex}"
    ent_b = f"b-ent-{uuid4().hex}"
    ent_idle = f"c-idle-{uuid4().hex}"
    ent_pinned = f"d-pin-{uuid4().hex}"
    ent_other = f"z-other-{uuid4().hex}"
    wa_uuid = f"wa-{uuid4().hex}"
    src_uuid = f"src-{uuid4().hex}"
    rr1, rr2, rr_def, rr_done = (f"rr-{i}-{uuid4().hex}" for i in range(4))

    matrix_store.execute(
        f"""
        CREATE (:Entity {{uuid: $ea, name: 'Keeper One', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', merged_from: ['old-1'], merge_audit: ['m1'],
                          created_at: {ts_claim}, last_accessed: {ts_claim}}})
        CREATE (:Entity {{uuid: $eb, name: 'Session Only', namespace: $ns, group_id: $ns,
                          scope: 'SESSION', created_at: {ts_claim}, last_accessed: {ts_claim}}})
        CREATE (:Entity {{uuid: $eidle, name: 'Old Idle', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', freshness: 'ACTIVE',
                          created_at: {ts_old}, last_accessed: {ts_old}}})
        CREATE (:Entity {{uuid: $epin, name: 'Old Pinned', namespace: $ns, group_id: $ns,
                          scope: 'PERSISTENT', freshness: 'ACTIVE', user_flagged: true,
                          created_at: {ts_old}, last_accessed: {ts_old}}})
        CREATE (:Entity {{uuid: $eoth, name: 'Foreign Entity', namespace: $other_ns, group_id: $other_ns,
                          scope: 'PERSISTENT', created_at: {ts_claim}}})
        CREATE (wa:WorkArtifact {{artifact_uuid: $wa, namespace: $ns}})
        CREATE (src:ArtifactSource {{source_uuid: $src}})
        CREATE (wa)-[:EMBODIED_IN]->(src)
        CREATE (:DerivedRederiveRepair {{repair_key: $rr1, item_uuid: $ea, item_kind: 'entity',
                                         namespace: $ns, status: 'pending', attempts: 0,
                                         created_at: {ts_old}}})
        CREATE (:DerivedRederiveRepair {{repair_key: $rr2, item_uuid: $eb, item_kind: 'entity',
                                         namespace: $ns, status: 'pending', attempts: 1,
                                         created_at: {ts_claim}}})
        CREATE (:DerivedRederiveRepair {{repair_key: $rrdef, item_uuid: $eidle, item_kind: 'entity',
                                         namespace: $ns, status: 'pending', attempts: 2,
                                         created_at: {ts_old}, deferred_at: {ts_later}}})
        CREATE (:DerivedRederiveRepair {{repair_key: $rrdone, item_uuid: $epin, item_kind: 'entity',
                                         namespace: $ns, status: 'done', attempts: 1,
                                         created_at: {ts_old}}})
        """,
        {
            "ns": ns,
            "other_ns": other_ns,
            "ea": ent_a,
            "eb": ent_b,
            "eidle": ent_idle,
            "epin": ent_pinned,
            "eoth": ent_other,
            "wa": wa_uuid,
            "src": src_uuid,
            "rr1": rr1,
            "rr2": rr2,
            "rrdef": rr_def,
            "rrdone": rr_done,
            "claim_ts": _iso_param(backend.name, claim_dt),
            "old_ts": _iso_param(backend.name, old_dt),
            "later_ts": _iso_param(backend.name, claim_dt + timedelta(minutes=1)),
        },
    )

    page1 = backend.secret_scan_page(ns, after="", limit=2)
    assert len(page1) == 2
    assert all(row["uuid"] != ent_other for row in page1)
    page2 = backend.secret_scan_page(ns, after=str(page1[-1]["uuid"]), limit=20)
    assert all(row["uuid"] > page1[-1]["uuid"] for row in page2)
    assert all(row["uuid"] != ent_other for row in page2)

    cand_names = set(backend.extraction_candidate_names(ns))
    assert "Keeper One" in cand_names
    assert "Session Only" not in cand_names
    assert "Foreign Entity" not in cand_names

    assert backend.fetch_artifact_source_owner(src_uuid) == wa_uuid
    assert backend.fetch_artifact_source_owner("missing-src") is None

    survivors = {row["survivor_uuid"]: row for row in backend.list_merge_survivors()}
    assert ent_a in survivors
    assert survivors[ent_a]["merged_from"] == ["old-1"]

    # suppressible_provenance returns an empty list cleanly when no suppressible assertions exist.
    assert backend.suppressible_provenance(namespace=ns, candidate_uuids=[ent_a]) == []

    # nominate_retire_candidates marks Old Idle as idle=True, Keeper One as idle=False,
    # and excludes user_flagged Old Pinned altogether.
    nominated = backend.nominate_retire_candidates(
        namespace=ns, idle_days=30, max_edge_count=2, scan_cap=50
    )
    by_uuid = {row["uuid"]: row for row in nominated}
    assert ent_idle in by_uuid and by_uuid[ent_idle]["idle"] is True
    assert ent_a in by_uuid and by_uuid[ent_a]["idle"] is False
    assert ent_pinned not in by_uuid

    # DerivedRederiveRepair: oldest pending first, deferred behind older non-deferred, done excluded.
    pending_rr = [
        row for row in backend.list_pending_derived_rederive(limit=50)
        if row["namespace"] == ns
    ]
    assert [row["repair_key"] for row in pending_rr] == [rr1, rr2, rr_def]

    loaded = backend.load_derived_rederive_item("entity", ent_a)
    assert loaded is not None and loaded.get("name") == "Keeper One"


@pytest.mark.online
def test_similar_count_leaves_out_memories_no_longer_in_use(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    """Retired, GONE and replaced look-alikes do not count; live and protected ones do (#2019)."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from graphiti_core.driver.driver import GraphProvider

    from menhir.domain.namespace import graphiti_search_scope_params
    from menhir.infrastructure.base.graph_reads import ENTITY_SEARCH_ADMISSION_QUERY
    from menhir.infrastructure.cypher_dialect import dialect_for
    from menhir.infrastructure.graphiti_client import GraphitiClient
    from menhir.infrastructure.live_visibility_cypher import similar_count_admission_query

    tag = f"similar-live-{uuid4().hex}"
    expected = {
        "plain": True, "one-live-source": True, "flagged": True, "view-current": True,
        "retention-source": True, "view-legacy-current": True, "counter-current": True,
        "gone": False, "retired": False, "sources-retired": False,
        "view-replaced": False, "view-retired": False, "counter-replaced": False,
    }
    dialect = dialect_for(matrix_store)
    try:
        matrix_store.execute(
            """
            CREATE (:Entity {uuid: $tag + '-plain', namespace: $tag, test_tag: $tag})
            CREATE (a:Entity {uuid: $tag + '-one-live-source', namespace: $tag, test_tag: $tag})
            CREATE (b:Entity {uuid: $tag + '-flagged', namespace: $tag, user_flagged: true, test_tag: $tag})
            CREATE (c:Entity {uuid: $tag + '-sources-retired', namespace: $tag, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-gone', namespace: $tag, freshness: 'GONE', test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-retired', namespace: $tag, memory_retired: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-view-current', namespace: $tag, is_view: true,
                             view_current: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-view-replaced', namespace: $tag, is_view: true,
                             view_current: false, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-view-legacy-current', namespace: $tag, is_view: true,
                             qs_current: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-counter-current', namespace: $tag, is_view: false,
                             is_quantstate: true, qs_current: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-counter-replaced', namespace: $tag, is_view: false,
                             is_quantstate: true, qs_current: false, test_tag: $tag})
            CREATE (d:Entity {uuid: $tag + '-retention-source', namespace: $tag, test_tag: $tag})
            CREATE (kept:Episodic {uuid: $tag + '-kept', namespace: $tag, user_flagged: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-view-retired', namespace: $tag, is_view: true,
                             view_current: true, retired: true, test_tag: $tag})
            CREATE (old:Episodic {uuid: $tag + '-old', namespace: $tag, memory_retired: true, test_tag: $tag})
            CREATE (now:Episodic {uuid: $tag + '-now', namespace: $tag, test_tag: $tag})
            CREATE (old)-[:MENTIONS]->(a), (now)-[:MENTIONS]->(a),
                   (old)-[:MENTIONS]->(b), (old)-[:MENTIONS]->(c),
                   (old)-[:MENTIONS]->(d), (kept)-[:RETENTION_SOURCE]->(d)
            """,
            {"tag": tag},
        )
        ids = [f"{tag}-{name}" for name in expected]
        params = {"uuids": ids, **graphiti_search_scope_params([tag])}
        rows = matrix_store.execute(similar_count_admission_query(dialect), params)
        assert {row["uuid"].removeprefix(f"{tag}-"): row["live"] for row in rows} == expected
        # Entity search admission returns every one of them and marks only the GONE one (#1976).
        searched = matrix_store.execute(ENTITY_SEARCH_ADMISSION_QUERY, params)
        assert {row["uuid"] for row in searched} == set(ids)
        assert [row["uuid"] for row in searched if row["removed"]] == [f"{tag}-gone"]

        async def execute_query(query: str, **kwargs: object) -> tuple[list[dict], None, None]:
            return matrix_store.execute(query, kwargs), None, None

        provider = GraphProvider.FALKORDB if dialect.native else GraphProvider.NEO4J
        nodes = [SimpleNamespace(uuid=uid, name="hit", labels=["Entity"]) for uid in ids]
        client = GraphitiClient(client=SimpleNamespace(
            driver=SimpleNamespace(provider=provider, execute_query=execute_query),
            search_=AsyncMock(return_value=SimpleNamespace(
                nodes=nodes, node_reranker_scores=[0.9] * len(nodes),
            )),
        ))
        assert asyncio.run(client.count_similar_by_cosine(
            "hit", exclude_uuid=f"{tag}-plain", min_cosine=0.8, group_ids=[tag],
        )) == 6
    finally:
        matrix_store.execute("MATCH (n {test_tag: $tag}) DETACH DELETE n", {"tag": tag})


@pytest.mark.online
def test_r1_bounded_search_admission_and_assertion_visibility_parity(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    """Ordinary synthetic reads keep verified positives on both backends."""
    from menhir.domain.namespace import graphiti_search_scope_params
    from menhir.infrastructure.base.graph_reads import ENTITY_SEARCH_ADMISSION_QUERY

    backend = build_graph_backend(matrix_store)
    tag = f"r1-search-{uuid4().hex}"
    own, other, sealed = f"{tag}-own", f"{tag}-other", f"{tag}-sealed"
    names = ["group", "marked", "rederive", "unknown", "foreign", "sealed"]
    future = encode_instant(datetime.now(UTC) + timedelta(days=7))
    past = encode_instant(datetime.now(UTC) - timedelta(days=7))
    vec = _vec_expr(backend.name, "vector")
    assertions = [
        {"id": "past", "namespace": own, "source": "plain", "when": past, "pending": False},
        {"id": "future", "namespace": own, "source": "plain", "when": future, "pending": False},
        {"id": "pending", "namespace": own, "source": "plain", "when": past, "pending": True},
        {"id": "marked", "namespace": own, "source": "erased", "when": past, "pending": False},
        {"id": "sealed", "namespace": sealed, "source": "plain", "when": past, "pending": False},
    ]
    assertion_time = "row.when" if backend.name == "falkor" else "datetime(row.when)"
    try:
        matrix_store.execute(
            """
            CREATE (:Entity {uuid: $tag + '-group', name: 'checked', group_id: $own, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-marked', name: 'ordinary', namespace: $own, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-rederive', namespace: $own,
                             rederive_pending: true, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-unknown', test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-foreign', namespace: $other, test_tag: $tag})
            CREATE (:Entity {uuid: $tag + '-sealed', namespace: $sealed, test_tag: $tag})
            CREATE (:ErasureMarker {subject_uuid: $tag + '-marked', test_tag: $tag})
            CREATE (:ErasureMarker {subject_uuid: $tag + '-source-erased', test_tag: $tag})
            CREATE (:EvidenceNamespaceFence {namespace_key: $sealed, erasing_ops: ['fixture'], test_tag: $tag})
            """,
            {"tag": tag, "own": own, "other": other, "sealed": sealed},
        )
        matrix_store.execute(
            f"""
            UNWIND $rows AS row
            CREATE (:TypedAssertion {{assertion_id: $tag + '-assertion-' + row.id,
                    namespace: row.namespace, episode_uuid: $tag + '-source-' + row.source,
                    stated_span: 'simple fixture', valid_at: {assertion_time},
                    activation_pending: row.pending, name_embedding: {vec}, test_tag: $tag}})
            """,
            {"tag": tag, "rows": assertions, "vector": [1.0, 0.0]},
        )
        ids = [f"{tag}-{name}" for name in names]
        search_rows = matrix_store.execute(
            ENTITY_SEARCH_ADMISSION_QUERY,
            {"uuids": ids, **graphiti_search_scope_params([own, sealed])},
        )
        assert [(row["uuid"], row["name"]) for row in search_rows] == [(ids[0], "checked")]
        assert list(backend.facet_graph_reader(namespace=own).fetch_facet_inputs(ids)) == [ids[0]]
        assertion_rows = backend.search_assertion_embeddings([1.0, 0.0], namespaces=[own, sealed])
        # Future-dated assertions are kept (labelled `future` downstream); equal cosine ties
        # break on assertion_id. Pending, erased-source and sealed-namespace rows stay out.
        assert [row["assertion_id"] for row in assertion_rows] == [
            f"{tag}-assertion-future", f"{tag}-assertion-past",
        ]
    finally:
        matrix_store.execute("MATCH (n {test_tag: $tag}) DETACH DELETE n", {"tag": tag})
