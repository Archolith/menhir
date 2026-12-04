from __future__ import annotations

import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import Mock

import pytest

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import ProjectionLifecycleCorruptionError, StaleProjectionWorkError
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.projection_lifecycle_repository import ProjectionLifecycleRepository
from menhir.infrastructure.projection_lifecycle_repository_encoding import _receipt_key, _target_json


def _definition(version: int = 1) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id="scalar-state-atomicity",
        version=version,
        input_assertion_types=frozenset({"scalar"}),
        output_view_kind="scalar_state",
        assertion_id_resolver=lambda assertion: str(assertion),
        assertion_type_resolver=lambda _assertion: "scalar",
        target_resolver=lambda _assertion: None,
        fold=lambda _target, _assertions, _as_of: None,  # type: ignore[arg-type]
    )


def _target(subject: str = "ent-atomicity") -> ProjectionTarget:
    return ProjectionTarget(
        namespace="tenant-a",
        subject_id=subject,
        key=("owned", "pre-1920"),
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@pytest.fixture(params=["neo4j", "falkor"])
def projection_graph(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return

    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "projection-atomicity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.parametrize(
    ("state", "expected_error", "message"),
    [
        ("target-mismatch", ProjectionLifecycleCorruptionError, "work_key does not match"),
        ("quarantined", ProjectionLifecycleCorruptionError, "cannot certify quarantined"),
        ("applied-ahead", StaleProjectionWorkError, "predates the applied generation"),
    ],
    ids=["persisted-target-mismatch", "quarantined-generation", "applied-generation-ahead"],
)
def test_projection_commit_rejects_persisted_fences_before_callback(
    projection_graph: Neo4jRepository | FalkorLiteRepository,
    state: str,
    expected_error: type[Exception],
    message: str,
) -> None:
    lifecycle = build_graph_backend(projection_graph).projection_lifecycle()
    lifecycle.activate()
    definition = _definition()
    lifecycle.publish_definition(definition, semantic_hash="persisted-work-fences")
    (token,) = lifecycle.dirty_targets(definition, [_target()], reason="persisted-fence-proof")

    assert projection_graph.execute(
        """
        MATCH (w:ProjectionWorkState {work_key: $work_key})
        SET w.target_json = CASE $state WHEN 'target-mismatch' THEN $other_target ELSE w.target_json END,
            w.quarantine_generation = CASE $state WHEN 'quarantined' THEN w.generation
                                          ELSE w.quarantine_generation END,
            w.quarantine_definition_version = CASE $state WHEN 'quarantined' THEN w.definition_version
                                                  ELSE w.quarantine_definition_version END,
            w.applied_generation = CASE $state WHEN 'applied-ahead' THEN w.generation + 1
                                       ELSE w.applied_generation END
        RETURN w.work_key AS work_key
        """,
        {"work_key": token.work_key, "state": state, "other_target": _target_json(_target("ent-other"))},
    ) == [{"work_key": token.work_key}]

    materialize = Mock(return_value=_hash("unexpected-materialization"))
    with pytest.raises(expected_error, match=message):
        lifecycle.commit(token, derivation_id="refused-materialization", materialize=materialize)
    materialize.assert_not_called()


@pytest.mark.online
@pytest.mark.parametrize("receipt_state", ["matching", "derivation-conflict", "hash-conflict"])
def test_projection_commit_checks_preexisting_receipt(
    projection_graph: Neo4jRepository | FalkorLiteRepository, receipt_state: str,
) -> None:
    lifecycle = build_graph_backend(projection_graph).projection_lifecycle()
    lifecycle.activate()
    definition = _definition()
    lifecycle.publish_definition(definition, semantic_hash="preexisting-receipt")
    (token,) = lifecycle.dirty_targets(definition, [_target()], reason="receipt-proof")

    derivation_id = "project-decisions"
    projection_hash = _hash("projection")
    receipt_key = _receipt_key(token.work_key, token.generation)
    stored_derivation = "different-derivation" if receipt_state == "derivation-conflict" else derivation_id
    stored_hash = _hash("different-projection") if receipt_state == "hash-conflict" else projection_hash
    projection_graph.execute(
        "CREATE (r:ProjectionDerivationReceipt) SET r = $receipt",
        {
            "receipt": {
                "receipt_key": receipt_key,
                "work_key": token.work_key,
                "definition_id": token.definition_id,
                "definition_version": token.definition_version,
                "target_json": _target_json(token.target),
                "target_present": token.target_present,
                "generation": token.generation,
                "derivation_id": stored_derivation,
                "projection_hash": stored_hash,
            },
        },
    )

    def snapshot() -> list[dict[str, Any]]:
        return projection_graph.execute(
            """
            MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
            MATCH (w:ProjectionWorkState {work_key: $work_key})
            MATCH (r:ProjectionDerivationReceipt {receipt_key: $receipt_key})
            RETURN properties(d) AS definition, properties(w) AS work, properties(r) AS receipt
            """,
            {"definition_id": token.definition_id, "work_key": token.work_key, "receipt_key": receipt_key},
        )

    (before,) = snapshot()
    materialize = Mock(return_value=projection_hash)
    if receipt_state == "matching":
        certificate = lifecycle.commit(token, derivation_id=derivation_id, materialize=materialize)
        assert certificate.projection_hash == projection_hash
        assert certificate.derivation_id == derivation_id
        assert certificate.generation == token.generation
        (after,) = snapshot()
        assert after["receipt"] == before["receipt"]
        assert lifecycle.pending() == ()
    else:
        with pytest.raises(ProjectionLifecycleCorruptionError, match="receipt/certificate did not match"):
            lifecycle.commit(token, derivation_id=derivation_id, materialize=materialize)
        assert snapshot() == [before]
        assert lifecycle.pending() == (token,)

    if receipt_state == "derivation-conflict" and isinstance(projection_graph, FalkorLiteRepository):
        materialize.assert_not_called()
    else:
        materialize.assert_called_once()


@pytest.mark.online
def test_projection_attempt_timeout_releases_shared_graph_lock(test_neo4j_repo) -> None:
    bounded = ProjectionLifecycleRepository(test_neo4j_repo, commit_timeout_s=0.5)
    healthy = ProjectionLifecycleRepository(test_neo4j_repo)
    healthy.activate()
    definition_a = _definition()
    definition_b = replace(definition_a, definition_id="second-lock-definition")
    for definition in (definition_a, definition_b):
        healthy.publish_definition(definition, semantic_hash=definition.definition_id)
    (a,) = healthy.dirty_targets(definition_a, [_target()], reason="stalled")
    (b,) = healthy.dirty_targets(definition_b, [_target()], reason="healthy")
    test_neo4j_repo.execute("CREATE (:ProjectionTestSharedLock {key:'shared'})")

    entered, release = Event(), Event()

    def write_shared(tx, value):
        tx.execute("MATCH (n:ProjectionTestSharedLock {key:'shared'}) SET n.value=$v", {"v": value})
        return value

    def stall(tx, _token):
        write_shared(tx, "first")
        entered.set()
        assert release.wait(timeout=12)
        raise RuntimeError("stalled callback released")

    with ThreadPoolExecutor(max_workers=2) as pool:
        stalled = pool.submit(bounded.commit, a, derivation_id="a", materialize=stall)
        try:
            assert entered.wait(timeout=5)
            next_lane = pool.submit(
                healthy.commit, b, derivation_id="b", materialize=lambda tx, _token: write_shared(tx, "second"),
            )
            assert next_lane.result(timeout=8).projection_hash == "second"
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="stalled callback released"):
            stalled.result(timeout=8)

    assert healthy.pending() == (a,)


@pytest.mark.online
def test_projection_lifecycle_only_one_concurrent_resolution_can_advance_a_generation(test_neo4j_repo) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    v1, v2 = _definition(1), _definition(2)
    lifecycle.publish_definition(v1, semantic_hash="race-resolve-v1")
    (old,) = lifecycle.dirty_targets(v1, [_target()], reason="old-work")
    lifecycle.publish_definition(v2, semantic_hash="race-resolve-v2")

    ready = Barrier(2, timeout=5)

    def resolve(operation, reason):
        ready.wait()
        return operation(v2, old, reason=reason)

    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = (
            pool.submit(resolve, lifecycle.migrate_retained_work, "migrate"),
            pool.submit(resolve, lifecycle.retire_retained_work, "retire"),
        )
        winners = []
        for decision in decisions:
            try:
                winners.append(decision.result(timeout=10))
            except StaleProjectionWorkError:
                continue

    (winner,) = winners
    assert winner.generation == old.generation + 1
    assert winner.target_present == (winner.reason == "migrate")
    assert lifecycle.pending() == (winner,)


@pytest.mark.online
def test_projection_lifecycle_live_certification_failure_rolls_back_materialization(
    test_neo4j_repo,
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    target = _target()
    lifecycle.publish_definition(definition, semantic_hash="atomicity-semantic-v1")
    token = lifecycle.dirty_targets(definition, [target], reason="rollback-proof")[0]

    receipt_key = hashlib.sha256(
        f"{token.work_key}\0{token.generation}".encode("utf-8")
    ).hexdigest()
    test_neo4j_repo.execute(
        """
        CREATE (:ProjectionDerivationReceipt {
            receipt_key:$receipt_key,
            derivation_id:'conflicting-preexisting-receipt'
        })
        """,
        {"receipt_key": receipt_key},
    )

    def materialize(tx: Neo4jTransaction, work_token: Any) -> str:
        tx.execute(
            """
            CREATE (:ProjectionLifecycleRollbackTestView {
                work_key:$work_key,
                generation:$generation
            })
            """,
            {
                "work_key": work_token.work_key,
                "generation": work_token.generation,
            },
        )
        return _hash("would-have-been-installed")

    with pytest.raises(ProjectionLifecycleCorruptionError):
        lifecycle.commit(
            token,
            derivation_id="rollback-derive",
            materialize=materialize,
        )

    assert test_neo4j_repo.execute(
        "MATCH (n:ProjectionLifecycleRollbackTestView) RETURN count(n) AS count"
    ) == [{"count": 0}]
    pending = lifecycle.pending()
    assert len(pending) == 1
    assert pending[0].work_key == token.work_key
    assert pending[0].generation == token.generation


@pytest.mark.online
def test_projection_lifecycle_live_retirement_can_be_certified_fresh_as_absent(
    test_neo4j_repo,
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    target = _target("ent-retired")
    lifecycle.publish_definition(definition, semantic_hash="retirement-semantic-v1")

    present = lifecycle.reconcile_all_targets(definition, [target])[0]
    present_hash = _hash("present:ent-retired")

    def install_present(tx: Neo4jTransaction, work_token: Any) -> str:
        tx.execute(
            """
            MERGE (n:ProjectionLifecycleRetirementTestView {work_key:$work_key})
            SET n.generation=$generation
            RETURN n.work_key AS work_key
            """,
            {
                "work_key": work_token.work_key,
                "generation": work_token.generation,
            },
        )
        return present_hash

    lifecycle.commit(
        present,
        derivation_id="present-derive",
        materialize=install_present,
    )

    retired = lifecycle.reconcile_all_targets(definition, [])[0]
    assert retired.target == target
    assert retired.target_present is False
    absent_hash = _hash("absent:ent-retired")

    def install_absence(tx: Neo4jTransaction, work_token: Any) -> str:
        tx.execute(
            """
            MATCH (n:ProjectionLifecycleRetirementTestView {work_key:$work_key})
            DETACH DELETE n
            """,
            {"work_key": work_token.work_key},
        )
        return absent_hash

    certificate = lifecycle.commit(
        retired,
        derivation_id="retirement-derive",
        materialize=install_absence,
    )

    assert certificate.target_present is False
    assert certificate.projection_hash == absent_hash
    assert test_neo4j_repo.execute(
        "MATCH (n:ProjectionLifecycleRetirementTestView) RETURN count(n) AS count"
    ) == [{"count": 0}]
    assert lifecycle.pending() == ()

    assessment = lifecycle.assess_freshness(
        definition_id=definition.definition_id,
        target=target,
        current_projection_hash=absent_hash,
    )
    assert assessment.fresh is True
    assert assessment.target_present is False
    assert lifecycle.assess_freshness(
        definition_id=definition.definition_id,
        target=target,
        current_projection_hash=present_hash,
    ).stale is True


@pytest.mark.online
def test_projection_lifecycle_live_definition_publication_waits_for_inflight_commit(
    test_neo4j_repo,
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    v1 = _definition(1)
    v2 = _definition(2)
    target = _target("ent-race")
    lifecycle.publish_definition(v1, semantic_hash="race-semantic-v1")
    token = lifecycle.dirty_targets(v1, [target], reason="race-work")[0]
    installed_hash = _hash("race-installed-v1")

    materializer_entered = Event()
    allow_commit = Event()
    publisher_started = Event()

    def materialize(tx: Neo4jTransaction, work_token: Any) -> str:
        materializer_entered.set()
        assert allow_commit.wait(timeout=5)
        tx.execute(
            """
            MERGE (n:ProjectionLifecycleRaceTestView {work_key:$work_key})
            SET n.generation=$generation
            RETURN n.work_key AS work_key
            """,
            {
                "work_key": work_token.work_key,
                "generation": work_token.generation,
            },
        )
        return installed_hash

    def commit_v1():
        return lifecycle.commit(
            token,
            derivation_id="race-derive-v1",
            materialize=materialize,
        )

    def publish_v2():
        publisher_started.set()
        return lifecycle.publish_definition(v2, semantic_hash="race-semantic-v2")

    with ThreadPoolExecutor(max_workers=2) as pool:
        commit_future = pool.submit(commit_v1)
        assert materializer_entered.wait(timeout=5)
        publish_future = pool.submit(publish_v2)
        assert publisher_started.wait(timeout=5)

        with pytest.raises(FutureTimeoutError):
            publish_future.result(timeout=0.2)

        allow_commit.set()
        certificate = commit_future.result(timeout=10)
        publication = publish_future.result(timeout=10)

    assert certificate.definition_version == 1
    assert publication.version == 2
    assert publication.invalidated_targets == 1

    pending = lifecycle.pending()
    assert len(pending) == 1
    assert pending[0].definition_version == 2
    assert pending[0].generation == token.generation + 1
    assert lifecycle.assess_freshness(
        definition_id=v2.definition_id,
        target=target,
        current_projection_hash=installed_hash,
    ).stale is True
