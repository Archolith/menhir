"""Exercise single-memory erasure through the runtime provider on both engines."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import (
    GraphBackend,
    GraphOperationNotImplemented,
    build_graph_backend,
)
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services.erasure_coordinator import ERASED, ERASED_INCOMPLETE, ErasureCoordinator


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "erasure.rdb")
        try:
            yield repo
        finally:
            repo.close()


def test_erasure_fence_requires_write_support() -> None:
    with pytest.raises(GraphOperationNotImplemented) as error:
        build_graph_backend(object()).erasure_fence()
    assert error.value.operation == "erasure_fence"


@pytest.mark.online
def test_retained_projection_operations_on_both_engines(erasure_repo) -> None:
    from dataclasses import replace

    from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
    from menhir.domain.projection_lifecycle import StaleProjectionDefinitionError

    definition = ProjectionDefinition(
        definition_id=f"retained-parity-{uuid4().hex}",
        version=1,
        input_assertion_types=frozenset({"scalar"}),
        output_view_kind="scalar_state",
        assertion_id_resolver=str,
        assertion_type_resolver=lambda _: "scalar",
        target_resolver=lambda _: (),
        fold=lambda *_: None,
    )
    queue = build_graph_backend(erasure_repo).projection_lifecycle()
    queue.activate()
    queue.publish_definition(definition, semantic_hash="v1")
    original = queue.dirty_targets(
        definition,
        [ProjectionTarget(subject_id=key, key=(key,), namespace="parity") for key in ("good", "bad")],
        reason="test",
    )
    good, bad = sorted(original, key=lambda token: token.target.subject_id, reverse=True)
    queue.publish_definition(replace(definition, version=2), semantic_hash="v2")
    erasure_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key:$key}) SET w.target_json = 'invalid'",
        {"key": bad.work_key},
    )

    assert queue.definition_current_version(definition.definition_id) == 2
    assert queue.retained_count(definition_id=definition.definition_id, below_version=2) == 2
    (token,) = queue.retained_work(definition_id=definition.definition_id, below_version=2)
    assert token.work_key == good.work_key
    assert queue.retained_token(good.work_key) == token
    assert queue.retained_token(bad.work_key) is None
    (quarantined,) = queue.quarantined_work(definition_id=definition.definition_id)
    assert quarantined["work_key"] == bad.work_key and quarantined["retained"] is True

    with pytest.raises(StaleProjectionDefinitionError):
        queue.resolve_retained_work_at_version(token, current_version=3, retire=False, reason="stale")
    assert queue.retained_token(good.work_key) == token
    resolved = queue.resolve_retained_work_at_version(token, current_version=2, retire=False, reason="migrate")
    assert (resolved.definition_version, resolved.generation) == (2, token.generation + 1)
    (summary,) = [r for r in queue.definition_summaries() if r["definition_id"] == definition.definition_id]
    assert (summary["pending"], summary["held"], summary["quarantined"]) == (1, 0, 1)

    report = {"definition_id": definition.definition_id, "installed_version": 2, "state": "done"}
    queue.record_preparation_report(report, host="parity-test")
    queue.record_preparation_report({**report, "state": "running"}, host="parity-test")
    (recorded,) = queue.preparation_reports(definition_id=definition.definition_id)
    assert recorded["state"] == "done" and recorded["host"] == "parity-test"


@pytest.mark.online
def test_named_graph_operations_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(erasure_repo)
    queue, twin, candidate, project = (str(uuid4()) for _ in range(4))
    namespace = f"named-operations-{candidate}"
    root = f"/test/{project}"
    erasure_repo.execute(
        """
        CREATE (:Episodic {uuid: $queue})
        CREATE (:Episodic {uuid: $twin, group_id: $ns, ingest_graphiti_publish_seq: 3,
                           ingest_graphiti_output_sha256: 'digest'})
        CREATE (:Entity {uuid: $candidate, namespace: $ns, scope: 'PERSISTENT',
                         freshness: 'CURRENT', name: 'candidate', summary: 'summary'})
        CREATE (:Entity {uuid: $project, structure_role: 'project', structure_project_id: $project,
                         structure_project: 'example', root_path: $root})
        """,
        {"queue": queue, "twin": twin, "candidate": candidate, "ns": namespace, "project": project, "root": root},
    )
    assert backend.find_conflict_scan_candidates(limit=5, cursor=None, namespace=namespace) == [
        {"uuid": candidate, "name": "candidate", "content": "summary", "namespace": namespace}
    ]
    assert backend.find_conflict_scan_candidates(limit=5, cursor=candidate, namespace=namespace) == []
    identities = [row for row in backend.list_project_identity_candidates() if row["id"] == project]
    assert identities == [{"id": project, "name": "example", "root": root, "last_scan": None, "entities": 1}]
    assert backend.replay_source_access(queue, twin)["seq"] == 3
    backend.restore_replay_episode_metadata(
        queue,
        {"processing_state": "PENDING", "resolved_episode_uuid": twin},
        ({"turn_id": queue, "role": " User ", "namespace": namespace},),
    )
    assert backend.read_turn_evidence_roles([queue]) == {queue: "user"}
    assert backend.read_replay_output(queue, twin) == ("digest", "PENDING")
    assert backend.replay_admitted_turns(queue)[0]["turn_id"] == queue
    assert [(row["twin"]["uuid"], row["queue"]["uuid"]) for row in backend.replay_published_sources(namespace)] == [
        (twin, queue)
    ]
    assert [row["id"] for row in backend.read_bench_graph_snapshot(namespace)["evidence"]] == [queue]
    assert {row["uuid"] for row in backend.subject_export_nodes(namespace) if row["uuid"]} == {candidate, twin}
    assert not backend.replay_target_is_empty()
    backend.reset_incomplete_replay_episode(queue)
    assert backend.read_replay_output(queue, twin) == ("digest", "PENDING")
    erasure_repo.execute(
        "MATCH (q:Episodic {uuid: $queue}) REMOVE q.resolved_episode_uuid",
        {"queue": queue},
    )
    backend.reset_incomplete_replay_episode(queue)
    assert backend.read_replay_output(queue, twin) == (None, None)


@pytest.mark.online
def test_snapshot_apply_uses_store_identity_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    from menhir.services.ingest_apply import snapshot_identity

    backend = build_graph_backend(erasure_repo)
    identity = backend.snapshot_store_identity()
    assert identity is not None
    store_id, created_at = identity
    assert store_id and created_at
    assert backend.snapshot_store_identity() == identity
    assert snapshot_identity(
        erasure_repo,
        generation="snapshot",
        dataset_sha256="b" * 64,
        database=erasure_repo.database,
    ) == {
        "generation": "snapshot",
        "dataset_sha256": "b" * 64,
        "database": erasure_repo.database,
        "store_id": store_id,
        "store_created": created_at,
    }


@pytest.mark.online
def test_source_embedding_visibility_and_retry_parity(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    """The repair page, explicit re-embed and coverage agree on the eligible population (#1361)."""
    namespace = f"source-parity-{uuid4().hex}"
    model = "parity-test-model"
    backend = build_graph_backend(erasure_repo)
    episodes = backend.episodes()
    if isinstance(erasure_repo, FalkorLiteRepository):
        erasure_repo.execute("CREATE INDEX FOR (m:ErasureMarker) ON (m.subject_uuid)")
    erasure_repo.execute(
        """
        UNWIND ['candidate', 'gone', 'marked', 'recent', 'retry', 'retired', 'visible'] AS id
        CREATE (:Episodic {uuid: id, namespace: $ns, source: 'user',
                           processing_state: 'READY', content: id,
                           scope: CASE WHEN id = 'candidate' THEN 'CANDIDATE' ELSE 'PERSISTENT' END,
                           freshness: CASE WHEN id = 'gone' THEN 'GONE' ELSE 'ACTIVE' END,
                           memory_retired: id = 'retired'})
        """,
        {"ns": namespace},
    )
    erasure_repo.execute("CREATE (:ErasureMarker {subject_uuid:'marked', namespace:$ns})", {"ns": namespace})
    # A repeated failure remains suppressed well beyond an hour but becomes retryable after a week.
    for key, days in (("recent", 6), ("retry", 8)):
        at = datetime.now(UTC) - timedelta(days=days)
        erasure_repo.execute(
            "MATCH (n:Episodic {uuid:$id}) SET n.source_embedding_failures = 3, "
            "n.source_embedding_last_failed_at = $at",
            {"id": key, "at": encode_instant(at) if isinstance(erasure_repo, FalkorLiteRepository) else at},
        )

    expected = ["recent", "retired", "retry", "visible"]
    listing = episodes.list_episodes_missing_content_embedding(namespace, model=model)
    assert [r["uuid"] for r in listing] == expected
    retries = episodes.list_episodes_missing_content_embedding(namespace, model=model, max_failures=3)
    assert [r["uuid"] for r in retries] == expected[1:]
    reembed = episodes.list_episodes_needing_reembed([namespace], model=model)
    assert [r["uuid"] for r in reembed] == expected
    _, coverage = backend.read_snapshot_receipts(
        [namespace], max_embedding_failures=3, embedding_model=model
    )
    assert coverage is not None and coverage.expected == len(expected)
    assert coverage.outcomes == {"failed": 2, "stale": 2}


@pytest.mark.online
def test_snapshot_receipt_tracks_the_current_vector_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    namespace = f"receipt-parity-{uuid4().hex}"
    model = "parity-test-model"
    backend = build_graph_backend(erasure_repo)
    episodes = backend.episodes()
    cases = ("current", "replaced", "undated", "malformed")
    erasure_repo.execute(
        """
        UNWIND $cases AS id
        CREATE (:Episodic {uuid: id, namespace: $namespace, source: 'user',
                           processing_state: 'READY', content: id})
        """,
        {"cases": cases, "namespace": namespace},
    )
    for case in cases:
        assert episodes.set_episode_content_embedding(
            case, [0.1, 0.2], model, expected_content=case, embedding_input_sha256="a" * 64
        )

    # Simulate a legacy writer replacing the vector while leaving the previous receipt in place.
    erasure_repo.execute(
        """
        MATCH (n:Episodic {uuid: 'replaced'}), (undated:Episodic {uuid: 'undated'}),
              (malformed:Episodic {uuid: 'malformed'})
        SET n.content_embedding = [0.3, 0.4], n.content_embedding_at = '2000-01-01T00:00:00Z',
            malformed.ingest_embedding_input_sha256 = 'invalid'
        REMOVE undated.ingest_embedding_input_at
        """
    )

    inventory, coverage = backend.read_snapshot_receipts(
        [namespace], max_embedding_failures=3, embedding_model=model
    )
    counts = inventory.by_namespace[namespace]
    assert counts is not None
    assert counts.source_memory_vectors == 4
    assert counts.source_memory_vector_receipts == 1
    assert coverage is not None
    assert coverage.expected == 4
    assert coverage.outcomes == {"complete": 1, "stale": 3}

    repairs = episodes.list_episodes_needing_reembed([namespace], model=model)
    assert [row["uuid"] for row in repairs] == ["malformed", "replaced", "undated"]


@pytest.mark.online
def test_audited_reads_through_adapter_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    ids = {key: str(uuid4()) for key in ("queue", "twin", "turn", "entity", "view", "placeholder", "unrelated")}
    project = f"audited-root-{ids['queue']}"
    namespace = f"audited-silo-{ids['queue']}"
    root = f"/test/{project}"
    erasure_repo.execute(
        """
        CREATE (q:Episodic {uuid: $queue, namespace: '', resolved_episode_uuid: $twin})
        CREATE (g:Episodic {uuid: $twin, namespace: $ns})
        CREATE (t:TurnEvidence {turn_id: $turn})
        CREATE (n:Entity {uuid: $entity, namespace: $ns, name: 'linked entity'})
        CREATE (v:Entity {uuid: $view, namespace: $ns, view_kind: 'scalar_state'})
        CREATE (:Entity {structure_project: $project, structure_role: 'project', root_path: $root})
        CREATE (:Entity {structure_project: $placeholder, structure_role: 'project'})
        CREATE (:Activity {uuid: $unrelated})
        CREATE (q)-[:ADMITTED_ON]->(t), (g)-[:MENTIONS]->(n), (g)-[:MENTIONS]->(v)
        """,
        {**ids, "project": project, "ns": namespace, "root": root},
    )
    adapter = MemoryGraphAdapter(erasure_repo)
    legacy_memory = adapter.fetch_memory_by_uuid(ids["queue"], namespace=" default ")
    assert legacy_memory is not None and legacy_memory["uuid"] == ids["queue"]
    assert adapter.fetch_memory_by_uuid(ids["queue"], namespace=namespace) is None
    entity = adapter.fetch_memory_by_uuid(ids["entity"], namespace=namespace)
    assert entity is not None and entity["name"] == "linked entity"
    assert adapter.fetch_memory_by_uuid(ids["unrelated"]) is None
    for anchor in (ids["queue"], ids["twin"], ids["turn"]):
        assert adapter.fetch_linked_entities_for_episode(anchor) == [
            {"uuid": ids["entity"], "name": "linked entity"}
        ]
    assert adapter.fetch_linked_entities_for_episode("missing") == []
    assert adapter.get_project_root_path(project) == root
    assert adapter.get_project_root_path(ids["placeholder"]) is None
    assert adapter.get_project_root_path(f"missing-{project}") is None


@pytest.mark.online
@pytest.mark.asyncio
async def test_single_memory_erasure_through_runtime_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ("queue", "twin", "survivor", "sole", "shared", "endpoint", "sole_fact", "shared_fact")
    ids = {name: str(uuid4()) for name in names}
    namespace = "erasure-parity"
    erasure_repo.execute(
        """
        CREATE (:Episodic {uuid: $queue, namespace: $ns, resolved_episode_uuid: $twin,
                           processing_state: 'READY', content: 'erase me'})
        CREATE (twin:Episodic {uuid: $twin, group_id: $ns, content: 'erase me'})
        CREATE (survivor:Episodic {uuid: $survivor, group_id: $ns, content: 'retain me'})
        CREATE (sole:Entity {uuid: $sole, group_id: $ns, name: 'sole source'})
        CREATE (shared:Entity {uuid: $shared, group_id: $ns, name: 'shared source'})
        CREATE (endpoint:Entity {uuid: $endpoint, group_id: $ns, name: 'endpoint'})
        CREATE (twin)-[:MENTIONS]->(sole), (twin)-[:MENTIONS]->(shared), (survivor)-[:MENTIONS]->(shared)
        CREATE (sole)-[:RELATES_TO {uuid: $sole_fact, fact: 'erase me',
                                   group_id: $ns, episodes: [$twin]}]->(endpoint)
        CREATE (shared)-[:RELATES_TO {uuid: $shared_fact, fact: 'shared fact',
                                     group_id: $ns, episodes: [$twin, $survivor]}]->(endpoint)
        """,
        {**ids, "ns": namespace},
    )
    db = tmp_path / "erasure.sqlite"
    adapter = MemoryGraphAdapter(erasure_repo)
    coordinator = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=adapter), process_session=None)
    runtime._erasure_coordinator = coordinator

    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES ('parity', ?, 'content', 'before', 'after', 'parity')",
            [(ids["queue"],), (ids["survivor"],)],
        )

    def states() -> tuple[list[str], dict[str, tuple[str | None, str | None]]]:
        with sqlite3.connect(db) as conn:
            journal = [row[0] for row in conn.execute("SELECT state FROM graph_operations")]
            revisions = {
                node: (old, new)
                for node, old, new in conn.execute("SELECT node_uuid, old_value, new_value FROM memory_revisions")
            }
        return journal, revisions

    names_by_id = {value: name for name, value in ids.items()}

    def present_nodes() -> set[str]:
        rows = erasure_repo.execute(
            "MATCH (n) WHERE n.uuid IN $ids RETURN n.uuid AS uuid", {"ids": list(ids.values())}
        )
        return {names_by_id[row["uuid"]] for row in rows}

    original_nodes = present_nodes()
    original_states = states()
    # Removing the implementation at the backend boundary must surface the named error.
    with monkeypatch.context() as missing:
        missing.setattr(type(adapter._backend), "erasure_derived_preview", GraphBackend.erasure_derived_preview)
        with pytest.raises(GraphOperationNotImplemented) as unsupported:
            await runtime.erase_memory(ids["queue"], namespace=namespace)
    assert unsupported.value.backend == adapter._backend.name
    assert unsupported.value.operation == "episodes.erasure_derived_preview"
    refusal = await runtime.erase_memory(ids["queue"], namespace="another-silo")
    assert refusal["reason"] == ERASED_INCOMPLETE
    assert refusal["incomplete_reasons"] == ["foreign_target"]
    assert present_nodes() == original_nodes
    assert states() == original_states

    preview = adapter.erasure_derived_preview([ids["queue"], ids["twin"]], twin_found=True)
    assert preview == {
        "entities_delete": [ids["sole"]],
        "entities_flag": [ids["shared"]],
        "edges_delete": [ids["sole_fact"]],
        "edges_flag": [ids["shared_fact"]],
        "unknown_provenance": 0,
        "twin_missing": False,
    }
    assert coordinator.erase_memory(ids["queue"], dry_run=True, caller_namespace=namespace)["dry_run"] is True
    assert present_nodes() == original_nodes
    assert states() == original_states

    outcome = await runtime.erase_memory(ids["queue"], namespace=namespace)
    assert outcome["reason"] == ERASED, outcome
    assert present_nodes() == {"survivor", "shared", "endpoint"}, outcome
    assert erasure_repo.execute(
        "MATCH ()-[r:RELATES_TO]->() WHERE r.uuid IN $ids RETURN r.uuid AS uuid, r.episodes AS episodes",
        {"ids": [ids["sole_fact"], ids["shared_fact"]]},
    ) == [{"uuid": ids["shared_fact"], "episodes": [ids["survivor"]]}]
    assert states() == (["COMMITTED"], {ids["queue"]: (None, None), ids["survivor"]: ("before", "after")})


@pytest.mark.online
def test_replay_carries_evidence_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(erasure_repo)
    namespace, queue, admitted, loose = [uuid4().hex for _ in range(4)]
    turns = [{"turn_id": loose, "namespace": namespace, "text": "loose", "role": "user"}]
    batch = [{
        "node": {"uuid": queue, "namespace": namespace, "content": "episode"},
        "turns": [{"turn_id": admitted, "namespace": namespace, "text": "admitted", "role": "user"}],
    }]
    # A replay retry preserves one copy of each node and exactly one admission edge.
    for _ in range(2):
        backend.write_replay_loose_turns(turns)
        backend.write_replay_verbatim_episodes(batch)
    assert [(row["turn_id"], row["text"]) for row in backend.replay_admitted_turns(queue)] == [
        (admitted, "admitted")
    ]
    assert erasure_repo.execute(
        "MATCH (turn:TurnEvidence {turn_id: $id}) RETURN turn.text AS text",
        {"id": loose},
    ) == [{"text": "loose"}]


@pytest.mark.online
@pytest.mark.parametrize("source_engine", ["neo4j", "falkor"])
def test_cross_engine_verbatim_replay_defers_then_resumes(
    source_engine: str,
    test_neo4j_repo: Neo4jRepository,
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from menhir.infrastructure.falkor import encode_instant
    from menhir.services.graphiti_replay import carry_verbatim

    pytest.importorskip("redislite.falkordb_client")
    falkor = FalkorLiteRepository(tmp_path / "verbatim.rdb")
    source, target = (test_neo4j_repo, falkor) if source_engine == "neo4j" else (falkor, test_neo4j_repo)
    ns, first, second, without_turn, p1, p2, t1, t2, loose, foreign = [uuid4().hex for _ in range(10)]
    instant = datetime(2026, 1, 1, 12, 20, 33, 123456, tzinfo=UTC)
    text = "2026-03-04T05:06:07Z"  # A timestamp-looking content string stays text.
    try:
        source.execute(
            """
            UNWIND $episodes AS row
            CREATE (q:Episodic {uuid: row.uuid, namespace: $ns, content: $text, queued_at: $at,
                                reference_time: $at, processing_state: 'READY',
                                processing_substage: 'verbatim_skipped', extraction_skipped_for: row.projection})
            WITH row, q
            UNWIND row.turns AS tid
            CREATE (q)-[:ADMITTED_ON]->(:TurnEvidence {turn_id: tid, namespace: $ns,
                        text: $text, recorded_at: $at, occurred_at: $at})
            """,
            {
                "ns": ns, "text": text,
                "at": instant if source_engine == "neo4j" else encode_instant(instant),
                "episodes": [
                    {"uuid": first, "projection": p1, "turns": [t1]},
                    {"uuid": second, "projection": p2, "turns": [t2]},
                    {"uuid": without_turn, "projection": p1, "turns": []},
                ],
            },
        )
        source.execute(
            """
            CREATE (:TurnEvidence {turn_id: $loose, namespace: $ns, text: $text, recorded_at: $at})
            CREATE (:TurnEvidence {turn_id: $foreign, namespace: 'foreign', text: 'other silo'})
            """,
            {"ns": ns, "loose": loose, "foreign": foreign, "text": text,
             "at": instant if source_engine == "neo4j" else encode_instant(instant)},
        )
        target.execute(
            """
            CREATE (:Episodic {uuid: $p1, namespace: $ns, processing_state: 'READY'})
            CREATE (:Episodic {uuid: $p2, namespace: $ns, processing_state: 'PENDING'})
            """,
            {"p1": p1, "p2": p2, "ns": ns},
        )

        def copied_episodes() -> list[dict[str, object]]:
            return target.execute(
                "MATCH (q:Episodic {namespace: $ns, processing_substage: 'verbatim_skipped'}) "
                "RETURN q.uuid AS uuid, q.content AS content, q.queued_at AS queued_at, "
                "q.reference_time AS reference_time ORDER BY uuid",
                {"ns": ns},
            )

        assert carry_verbatim(source, target, ns) == 3
        assert {row["uuid"] for row in copied_episodes()} == {first, without_turn}
        target.execute(
            "MATCH (q:Episodic {uuid: $uuid}) SET q.processing_state = 'READY'", {"uuid": p2}
        )
        assert carry_verbatim(source, target, ns) == 4
        rows = copied_episodes()
        assert [row["uuid"] for row in rows] == sorted([first, second, without_turn])
        turns = target.execute(
            "MATCH (t:TurnEvidence) RETURN t.turn_id AS id, t.text AS content, "
            "t.recorded_at AS recorded_at, t.occurred_at AS occurred_at"
        )
        assert sorted(row["id"] for row in turns) == sorted([t1, t2, loose])
        target_backend = build_graph_backend(target)
        assert [row["turn_id"] for row in target_backend.replay_admitted_turns(first)] == [t1]
        assert [row["turn_id"] for row in target_backend.replay_admitted_turns(second)] == [t2]
        assert target_backend.replay_admitted_turns(without_turn) == ()
        assert all(row["content"] == text for row in rows + turns)
        stamps = [row[field] for row in rows for field in ("queued_at", "reference_time")]
        stamps.extend(row["recorded_at"] for row in turns)
        stamps.extend(row["occurred_at"] for row in turns if row["id"] != loose)
        if source_engine == "neo4j":
            assert stamps == [encode_instant(instant)] * len(stamps)
        else:
            assert all(stamp.to_native() == instant for stamp in stamps)
    finally:
        falkor.close()


@pytest.mark.online
def test_cross_engine_verbatim_replay_refuses_unrepresentable_instants_before_writing(
    test_neo4j_repo: Neo4jRepository, tmp_path: Path,
) -> None:
    from menhir.services.graphiti_replay import carry_verbatim

    pytest.importorskip("redislite.falkordb_client")
    namespace, projection, queue, loose = (uuid4().hex for _ in range(4))
    test_neo4j_repo.execute(
        """
        CREATE (:Episodic {uuid: $queue, namespace: $ns, processing_state: 'READY',
                           processing_substage: 'verbatim_skipped', extraction_skipped_for: $projection,
                           queued_at: datetime('2026-01-01T00:00:00.123456789Z')})
        CREATE (:TurnEvidence {turn_id: $loose, namespace: $ns, text: 'uncopied'})
        """,
        {"ns": namespace, "projection": projection, "queue": queue, "loose": loose},
    )
    target = FalkorLiteRepository(tmp_path / "verbatim-precision.rdb")
    try:
        target.execute(
            "CREATE (:Episodic {uuid: $uuid, processing_state: 'READY'})", {"uuid": projection}
        )
        with pytest.raises(ValueError, match="finer than microseconds"):
            carry_verbatim(test_neo4j_repo, target, namespace)
        assert target.execute("MATCH (n) RETURN count(n) AS nodes") == [{"nodes": 1}]
    finally:
        target.close()


@pytest.mark.online
@pytest.mark.parametrize("source_engine", ["neo4j", "falkor"])
def test_worker_replay_seed_preserves_receipts_after_interruption(
    source_engine: str, test_neo4j_repo: Neo4jRepository, tmp_path: Path,
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime

    from neo4j.time import DateTime

    from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
    from menhir.infrastructure.falkor import encode_instant
    from menhir.services.graphiti_replay import SourceEpisode, seed_target

    pytest.importorskip("redislite.falkordb_client")
    embedded = FalkorLiteRepository(tmp_path / "replay-seed.rdb")
    source, target = (test_neo4j_repo, embedded) if source_engine == "neo4j" else (embedded, test_neo4j_repo)
    queue, twin, turn, namespace = (uuid4().hex for _ in range(4))
    instant = datetime(2026, 1, 4, 5, 6, 7, 123456, tzinfo=UTC)
    clock = instant if source_engine == "neo4j" else encode_instant(instant)
    text = "2026-07-08T00:00:00Z"
    try:
        source.execute(
            """
            CREATE (q:Episodic {uuid: $q, namespace: $ns, source: 'user', processing_state: 'READY',
                content: $text, queued_at: $at, reference_time: $at, content_embedding: [0.1, 0.2],
                content_embedding_model: 'parity-embedder', content_embedding_at: $at,
                ingest_embedding_input_version: $version, ingest_embedding_input_sha256: $digest,
                ingest_embedding_input_at: $at})
            CREATE (q)-[:ADMITTED_ON]->(:TurnEvidence {turn_id: $turn, namespace: $ns,
                text: $text, role: 'user', recorded_at: $at, occurred_at: $at})
            """,
            {"q": queue, "ns": namespace, "text": text, "at": clock, "turn": turn,
             "version": SOURCE_EMBEDDING_INPUT_VERSION, "digest": "c" * 64},
        )
        [payload] = source.execute(
            "MATCH (q:Episodic {uuid: $uuid}) RETURN properties(q) AS episode", {"uuid": queue}
        )
        captured = SourceEpisode(
            namespace=namespace, queue_uuid=queue, twin_uuid=twin, queue=payload["episode"], twin_row={},
            turn_evidence=build_graph_backend(source).replay_admitted_turns(queue),
        )
        adapter = MemoryGraphAdapter(target)
        seed_target(adapter, captured)
        target.execute(
            "MATCH (q:Episodic {uuid: $uuid}) SET q.processing_state = 'ENRICHING', q.content = 'interrupted'",
            {"uuid": queue},
        )
        invalid = replace(captured, turn_evidence=({**captured.turn_evidence[0], "recorded_at": "not an instant"},))
        with pytest.raises(ValueError):
            seed_target(adapter, invalid)
        assert target.execute(
            "MATCH (q:Episodic {uuid: $uuid}) RETURN q.content AS content", {"uuid": queue}
        ) == [{"content": "interrupted"}]

        seed_target(adapter, captured)
        [row] = target.execute(
            "MATCH (q:Episodic {uuid: $uuid}) RETURN properties(q) AS episode", {"uuid": queue}
        )
        episode = row["episode"]
        assert (episode["processing_state"], episode["content"]) == ("PENDING", text)
        assert episode["content_embedding"] == pytest.approx([0.1, 0.2])
        assert episode["ingest_embedding_input_sha256"] == "c" * 64
        assert episode["ingest_embedding_input_version"] == SOURCE_EMBEDDING_INPUT_VERSION
        [admitted] = adapter.backend.replay_admitted_turns(queue)
        assert (admitted["turn_id"], admitted["text"]) == (turn, text)
        assert target.execute(
            "MATCH (t:TurnEvidence {turn_id: $id}) RETURN count(t) AS total", {"id": turn}
        ) == [{"total": 1}]
        stamps = [episode[key] for key in (
            "queued_at", "reference_time", "content_embedding_at", "ingest_embedding_input_at"
        )] + [admitted[key] for key in ("recorded_at", "occurred_at")]
        if source_engine == "neo4j":
            assert stamps == [encode_instant(instant)] * len(stamps)
        else:
            assert all(isinstance(stamp, DateTime) and stamp.to_native() == instant for stamp in stamps)
    finally:
        embedded.close()


@pytest.mark.online
def test_replay_semantic_digest_matches_live_neo4j_and_falkor(
    tmp_path: Path, test_neo4j_repo: Neo4jRepository,
) -> None:
    """Identical Graphiti stage outputs hash identically on live Neo4j and FalkorDBLite."""
    pytest.importorskip("redislite.falkordb_client")

    from menhir.cli.ingest_replay import semantic_digest, semantic_rows

    ns = f"replay-digest-parity-{uuid4().hex[:8]}"
    e1, e2, twin, rel_id, m_id = (str(uuid4()) for _ in range(5))
    params = {"ns": ns, "e1": e1, "e2": e2, "twin": twin, "rel_id": rel_id, "m_id": m_id}

    neo4j_repo = test_neo4j_repo
    falkor_repo = FalkorLiteRepository(tmp_path / "replay-digest.rdb")
    try:
        neo4j_repo.execute(
            """
            CREATE (a:Entity {uuid: $e1, group_id: $ns, namespace: $ns, name: 'Ana', summary: 's',
                              created_at: datetime('2026-01-01T00:00:00Z')})
            CREATE (b:Entity {uuid: $e2, group_id: $ns, namespace: $ns, name: 'Bo', summary: 't',
                              created_at: datetime('2026-01-01T00:00:00Z')})
            CREATE (ep:Episodic {uuid: $twin, group_id: $ns, namespace: $ns, content: 'hi',
                                 valid_at: datetime('2026-01-01T00:00:00Z'),
                                 ingest_graphiti_publish_seq: 1})
            CREATE (a)-[:RELATES_TO {uuid: $rel_id, group_id: $ns, namespace: $ns, fact: 'f',
                                     valid_at: datetime('2026-01-01T00:00:00Z')}]->(b)
            CREATE (ep)-[:MENTIONS {uuid: $m_id, group_id: $ns}]->(a)
            """,
            params,
        )
        falkor_repo.execute(
            """
            CREATE (a:Entity {uuid: $e1, group_id: $ns, namespace: $ns, name: 'Ana', summary: 's',
                              created_at: '2026-01-01T00:00:00Z'})
            CREATE (b:Entity {uuid: $e2, group_id: $ns, namespace: $ns, name: 'Bo', summary: 't',
                              created_at: '2026-01-01T00:00:00Z'})
            CREATE (ep:Episodic {uuid: $twin, group_id: $ns, namespace: $ns, content: 'hi',
                                 valid_at: '2026-01-01T00:00:00Z',
                                 ingest_graphiti_publish_seq: 1})
            CREATE (a)-[:RELATES_TO {uuid: $rel_id, group_id: $ns, namespace: $ns, fact: 'f',
                                     valid_at: '2026-01-01T00:00:00Z'}]->(b)
            CREATE (ep)-[:MENTIONS {uuid: $m_id, group_id: $ns}]->(a)
            """,
            params,
        )
        assert semantic_rows(neo4j_repo, ns) == semantic_rows(falkor_repo, ns)
        assert semantic_digest(neo4j_repo, ns) == semantic_digest(falkor_repo, ns)
    finally:
        falkor_repo.close()


@pytest.mark.online
@pytest.mark.asyncio
async def test_erasure_strips_every_text_property_of_a_shared_entity_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
    tmp_path: Path,
) -> None:
    """CF-330 on both engines: a shared entity keeps only structural keys and ``rederive_*``.

    Graphiti custom attributes are top-level text properties; any of them may restate the erased
    memory, so the erasure removes every key that is not structural, not only a fixed few (#1220).
    """
    from menhir.infrastructure.graph_text_inventory import ENTITY_STRUCTURAL_PROPERTIES

    ids = {name: str(uuid4()) for name in ("queue", "twin", "survivor", "shared", "endpoint", "fact")}
    namespace = "erasure-text-parity"
    erasure_repo.execute(
        """
        CREATE (:Episodic {uuid: $queue, namespace: $ns, resolved_episode_uuid: $twin,
                           processing_state: 'READY', content: 'erase me'})
        CREATE (twin:Episodic {uuid: $twin, group_id: $ns, content: 'erase me'})
        CREATE (survivor:Episodic {uuid: $survivor, group_id: $ns, content: 'retain me'})
        CREATE (shared:Entity {uuid: $shared, group_id: $ns, name: 'shared source',
                               summary: 'restates erase me', original_content: 'erase me',
                               occupation: 'nurse, from the erased memory',
                               hometown: 'erase me town'})
        CREATE (endpoint:Entity {uuid: $endpoint, group_id: $ns, name: 'endpoint'})
        CREATE (twin)-[:MENTIONS]->(shared), (survivor)-[:MENTIONS]->(shared)
        CREATE (shared)-[:RELATES_TO {uuid: $fact, fact: 'shared fact',
                                     group_id: $ns, episodes: [$twin, $survivor]}]->(endpoint)
        """,
        {**ids, "ns": namespace},
    )
    db = tmp_path / "erasure.sqlite"
    adapter = MemoryGraphAdapter(erasure_repo)
    coordinator = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=adapter), process_session=None)
    runtime._erasure_coordinator = coordinator

    outcome = await runtime.erase_memory(ids["queue"], namespace=namespace)
    assert outcome["reason"] == ERASED, outcome

    rows = erasure_repo.execute(
        "MATCH (e:Entity {uuid: $u}) RETURN keys(e) AS keys, e.summary AS summary",
        {"u": ids["shared"]},
    )
    assert len(rows) == 1, "the shared entity survives the erasure (another episode supports it)"
    allowed = set(ENTITY_STRUCTURAL_PROPERTIES) | {"summary"}
    leftover = {k for k in rows[0]["keys"] if k not in allowed and not k.startswith("rederive_")}
    assert leftover == set(), f"text properties survived the erasure: {sorted(leftover)}"
    assert rows[0]["summary"] == ""


@pytest.mark.online
def test_fetch_node_receipts_namespace_scope_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(erasure_repo)
    ent_a, ent_b, ep_a, ep_b = (str(uuid4()) for _ in range(4))
    erasure_repo.execute(
        """
        CREATE (na:Entity {uuid: $ea, namespace: 'A', group_id: 'A', name: 'A node'})
        CREATE (nb:Entity {uuid: $eb, namespace: 'B', group_id: 'B', name: 'B node'})
        CREATE (pa:Episodic {uuid: $pa, namespace: 'A', group_id: 'A', content: 'a ep', source: 's'})
        CREATE (pb:Episodic {uuid: $pb, namespace: 'B', group_id: 'B', content: 'b ep', source: 's'})
        CREATE (pa)-[:MENTIONS]->(na)
        CREATE (pb)-[:MENTIONS]->(nb)
        CREATE (pb)-[:MENTIONS]->(na)
        """,
        {"ea": ent_a, "eb": ent_b, "pa": ep_a, "pb": ep_b},
    )
    row_a = backend.fetch_node_receipts(ent_a, namespace="A")
    assert row_a is not None
    assert {ep["uuid"] for ep in row_a["episodes"]} == {ep_a}
    assert backend.fetch_node_receipts(ent_b, namespace="A") is None
    assert backend.fetch_node_receipts(ent_a, namespace="B") is None
    row_b = backend.fetch_node_receipts(ent_b, namespace="B")
    assert row_b is not None and {ep["uuid"] for ep in row_b["episodes"]} == {ep_b}
    row_all = backend.fetch_node_receipts(ent_a)
    assert row_all is not None and {ep["uuid"] for ep in row_all["episodes"]} == {ep_a, ep_b}


@pytest.mark.online
def test_consolidation_session_skips_memory_retired_on_both_engines(
    erasure_repo: Neo4jRepository | FalkorLiteRepository,
) -> None:
    backend = build_graph_backend(erasure_repo)
    cons = backend.consolidation()
    live, retired = (str(uuid4()) for _ in range(2))
    sid = f"sess-{uuid4().hex}"
    erasure_repo.execute(
        """
        CREATE (:Entity {uuid: $live, namespace: 'A', group_id: 'A', name: 'live',
                         scope: 'SESSION', session_id: $sid, content: 'live'})
        CREATE (:Entity {uuid: $retired, namespace: 'A', group_id: 'A', name: 'retired',
                         scope: 'SESSION', session_id: $sid, content: 'retired',
                         memory_retired: true})
        """,
        {"live": live, "retired": retired, "sid": sid},
    )
    assert [r["uuid"] for r in cons.fetch_session_entities(session_id=sid)] == [live]
    assert cons.promote_to_persistent([live, retired]) == [live]
    rows = erasure_repo.execute(
        "MATCH (n:Entity) WHERE n.uuid IN $ids RETURN n.uuid AS uuid, n.scope AS scope ORDER BY uuid",
        {"ids": [live, retired]},
    )
    by_uuid = {r["uuid"]: r["scope"] for r in rows}
    assert by_uuid == {live: "PERSISTENT", retired: "SESSION"}
