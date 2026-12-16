from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError,
    ProjectionWorkAlreadyCompletedError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.projection_lifecycle_repository import (
    PROJECTION_LIFECYCLE_SCHEMA_QUERIES,
    ProjectionLifecycleRepository,
)


def _definition(version: int = 1) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id="scalar-state",
        version=version,
        input_assertion_types=frozenset({"scalar"}),
        output_view_kind="scalar_state",
        assertion_id_resolver=lambda assertion: str(assertion),
        assertion_type_resolver=lambda _assertion: "scalar",
        target_resolver=lambda _assertion: None,
        fold=lambda _target, _assertions, _as_of: None,  # type: ignore[arg-type]
    )


def _target(subject: str = "ent-1") -> ProjectionTarget:
    return ProjectionTarget(
        namespace="tenant-a",
        subject_id=subject,
        key=("owned", "pre-1920"),
    )


def _target_json(target: ProjectionTarget) -> str:
    return json.dumps(
        {
            "key": list(target.key),
            "namespace": target.namespace,
            "subject_id": target.subject_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _work_row(
    repository: ProjectionLifecycleRepository,
    target: ProjectionTarget,
    *,
    version: int = 1,
    generation: int = 1,
    target_present: bool = True,
    reason: str = "assertion_written",
    applied_generation: int | None = None,
) -> dict[str, Any]:
    row = {
        "work_key": repository.work_key("scalar-state", target),
        "definition_id": "scalar-state",
        "definition_version": version,
        "target_json": _target_json(target),
        "generation": generation,
        "target_present": target_present,
        "reason": reason,
    }
    if applied_generation is not None:
        row["applied_generation"] = applied_generation
    return row


class ScriptedTransaction:
    def __init__(self, script: list[tuple[str, list[dict[str, Any]]]]) -> None:
        self.script = list(script)
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.executed.append((query, params or {}))
        if not self.script:
            raise AssertionError(f"unexpected transaction query: {query}")
        expected, rows = self.script.pop(0)
        assert expected in query
        return [dict(row) for row in rows]


class ScriptedNeo4j:
    def __init__(
        self,
        *,
        direct: list[tuple[str, list[dict[str, Any]]]] | None = None,
        transactions: list[list[tuple[str, list[dict[str, Any]]]]] | None = None,
    ) -> None:
        self.direct = list(direct or [])
        self.transactions = list(transactions or [])
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.transaction_history: list[ScriptedTransaction] = []

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.executed.append((query, params or {}))
        if not self.direct:
            # DDL activation returns no rows and can issue several statements.
            if query in PROJECTION_LIFECYCLE_SCHEMA_QUERIES:
                return []
            raise AssertionError(f"unexpected direct query: {query}")
        expected, rows = self.direct.pop(0)
        assert expected in query
        return [dict(row) for row in rows]

    def execute_write(self, work: Callable[[ScriptedTransaction], Any]) -> Any:
        if not self.transactions:
            raise AssertionError("unexpected write transaction")
        transaction = ScriptedTransaction(self.transactions.pop(0))
        self.transaction_history.append(transaction)
        result = work(transaction)  # type: ignore[arg-type]
        if transaction.script:
            raise AssertionError(f"unconsumed transaction steps: {transaction.script}")
        return result


@pytest.mark.unit
def test_activation_is_additive_and_feature_scoped() -> None:
    fake = ScriptedNeo4j()
    repository = ProjectionLifecycleRepository(fake)

    repository.activate()

    assert [query for query, _params in fake.executed] == list(
        PROJECTION_LIFECYCLE_SCHEMA_QUERIES
    )
    ddl = "\n".join(PROJECTION_LIFECYCLE_SCHEMA_QUERIES)
    assert "ProjectionDefinitionState" in ddl
    assert "ProjectionWorkState" in ddl
    assert "ProjectionDerivationReceipt" in ddl
    assert "MutationProjection" not in ddl


@pytest.mark.unit
def test_publish_is_idempotent_but_same_version_semantic_drift_fails_closed() -> None:
    first_fake = ScriptedNeo4j(
        transactions=[
            [
                ("MERGE (d:ProjectionDefinitionState", [
                    {"current_version": 0, "current_semantic_hash": ""}
                ]),
                ("OPTIONAL MATCH (w:ProjectionWorkState", [{"invalidated_targets": 2}]),
            ]
        ]
    )
    first = ProjectionLifecycleRepository(first_fake).publish_definition(
        _definition(1),
        semantic_hash="semantic-v1",
    )
    assert first.changed is True
    assert first.invalidated_targets == 2
    update_query = first_fake.transaction_history[0].executed[1][0]
    assert "w.generation=coalesce(w.generation,0)+1" in update_query
    assert "w.certified_projection_hash=null" in update_query

    replay_fake = ScriptedNeo4j(
        transactions=[
            [
                ("MERGE (d:ProjectionDefinitionState", [
                    {"current_version": 1, "current_semantic_hash": "semantic-v1"}
                ]),
            ]
        ]
    )
    replay = ProjectionLifecycleRepository(replay_fake).publish_definition(
        _definition(1),
        semantic_hash="semantic-v1",
    )
    assert replay.changed is False

    collision_fake = ScriptedNeo4j(
        transactions=[
            [
                ("MERGE (d:ProjectionDefinitionState", [
                    {"current_version": 1, "current_semantic_hash": "semantic-v1"}
                ]),
            ]
        ]
    )
    with pytest.raises(ProjectionLifecycleCorruptionError):
        ProjectionLifecycleRepository(collision_fake).publish_definition(
            _definition(1),
            semantic_hash="different-code-same-version",
        )


@pytest.mark.unit
def test_old_definition_publisher_cannot_move_shared_version_back() -> None:
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MERGE (d:ProjectionDefinitionState", [
                    {"current_version": 3, "current_semantic_hash": "semantic-v3"}
                ]),
            ]
        ]
    )
    with pytest.raises(StaleProjectionDefinitionError):
        ProjectionLifecycleRepository(fake).publish_definition(
            _definition(2),
            semantic_hash="semantic-v2",
        )


@pytest.mark.unit
def test_dirty_target_advances_exact_current_definition_generation() -> None:
    target = _target()
    placeholder = ScriptedNeo4j()
    key = ProjectionLifecycleRepository(placeholder).work_key("scalar-state", target)
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
                ("UNWIND $targets AS row", [{
                    "work_key": key,
                    "definition_id": "scalar-state",
                    "definition_version": 1,
                    "target_json": _target_json(target),
                    "generation": 4,
                    "target_present": True,
                    "reason": "assertion_written",
                }]),
            ]
        ]
    )

    token = ProjectionLifecycleRepository(fake).dirty_targets(
        _definition(1),
        [target],
        reason="assertion_written",
    )[0]

    assert token.generation == 4
    assert token.target == target
    assert token.target_present is True

    stale = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 2}]),
            ]
        ]
    )
    with pytest.raises(StaleProjectionDefinitionError):
        ProjectionLifecycleRepository(stale).dirty_targets(
            _definition(1),
            [target],
            reason="assertion_written",
        )


@pytest.mark.unit
def test_authoritative_target_reconciliation_discovers_removals_without_redirtying_unchanged() -> None:
    target_a = _target("ent-a")
    target_b = _target("ent-b")
    target_c = _target("ent-c")
    keys = {
        target.subject_id: ProjectionLifecycleRepository(ScriptedNeo4j()).work_key(
            "scalar-state", target
        )
        for target in (target_a, target_b, target_c)
    }
    existing_a = {
        **_work_row(
            ProjectionLifecycleRepository(ScriptedNeo4j()),
            target_a,
            generation=2,
            target_present=True,
            reason="prior",
        )
    }
    existing_b = {
        **_work_row(
            ProjectionLifecycleRepository(ScriptedNeo4j()),
            target_b,
            generation=4,
            target_present=False,
            reason="prior-retire",
        )
    }
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
                ("MATCH (w:ProjectionWorkState", [existing_a, existing_b]),
                ("UNWIND $targets AS row", [
                    {
                        "work_key": keys["ent-b"],
                        "definition_id": "scalar-state",
                        "definition_version": 1,
                        "target_json": _target_json(target_b),
                        "generation": 5,
                        "target_present": True,
                        "reason": "target_set_reconciled",
                    },
                    {
                        "work_key": keys["ent-c"],
                        "definition_id": "scalar-state",
                        "definition_version": 1,
                        "target_json": _target_json(target_c),
                        "generation": 1,
                        "target_present": True,
                        "reason": "target_set_reconciled",
                    },
                ]),
                ("UNWIND $targets AS row", [{
                    "work_key": keys["ent-a"],
                    "definition_id": "scalar-state",
                    "definition_version": 1,
                    "target_json": _target_json(target_a),
                    "generation": 3,
                    "target_present": False,
                    "reason": "target_set_reconciled",
                }]),
            ]
        ]
    )

    changed = ProjectionLifecycleRepository(fake).reconcile_all_targets(
        _definition(1),
        [target_b, target_c],
    )

    by_subject = {token.target.subject_id: token for token in changed}
    assert set(by_subject) == {"ent-a", "ent-b", "ent-c"}
    assert by_subject["ent-a"].target_present is False
    assert by_subject["ent-a"].generation == 3
    assert by_subject["ent-b"].target_present is True
    assert by_subject["ent-b"].generation == 5
    assert by_subject["ent-c"].generation == 1


@pytest.mark.unit
def test_pending_definition_scoping_happens_before_limit() -> None:
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    row = _work_row(seed, _target("scalar-only"), generation=2)
    row["current_definition_version"] = 1
    fake = ScriptedNeo4j(direct=[("MATCH (w:ProjectionWorkState)", [row])])

    pending = ProjectionLifecycleRepository(fake).pending(
        definition_id="scalar-state", limit=1,
    )

    assert len(pending) == 1
    assert pending[0].target.subject_id == "scalar-only"
    query, params = fake.executed[0]
    assert "WHERE w.definition_id = $definition_id" in query
    assert query.index("WHERE w.definition_id = $definition_id") < query.index("LIMIT $limit")
    assert params["definition_id"] == "scalar-state"
    assert params["limit"] >= 1
    assert params["seen_keys"] == []


@pytest.mark.unit
@pytest.mark.parametrize("definition_id", ["", "  ", 1, False])
def test_pending_rejects_invalid_definition_filter(definition_id: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        ProjectionLifecycleRepository(ScriptedNeo4j()).pending(
            definition_id=definition_id,  # type: ignore[arg-type]
        )


@pytest.mark.unit
@pytest.mark.parametrize("definition_version", [0, True, "2"])
def test_pending_rejects_invalid_version_filter(definition_version: object) -> None:
    with pytest.raises(ValueError, match="definition_version must be an integer"):
        ProjectionLifecycleRepository(ScriptedNeo4j()).pending(
            definition_id="scalar-state",
            definition_version=definition_version,  # type: ignore[arg-type]
        )


@pytest.mark.unit
def test_pending_requires_definition_for_version_filter() -> None:
    with pytest.raises(ValueError, match="requires a definition_id"):
        ProjectionLifecycleRepository(ScriptedNeo4j()).pending(definition_version=2)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("target_json", "{invalid-json", "valid JSON"),
        ("definition_version", float("inf"), "invalid version/generation"),
        ("current_definition_version", float("inf"), "invalid definition version"),
    ],
)
def test_scoped_pending_quarantines_corrupt_first_page_then_finds_valid_work(
    field: str, value: object, reason: str,
) -> None:
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    corrupt = _work_row(seed, _target("bad-1"), generation=2)
    corrupt["current_definition_version"] = 1
    corrupt[field] = value
    valid = _work_row(seed, _target("good-1"), generation=2)
    valid["current_definition_version"] = 1
    fake = ScriptedNeo4j(
        direct=[
            ("MATCH (w:ProjectionWorkState)", [corrupt]),
            ("MATCH (w:ProjectionWorkState)", [valid]),
        ],
        transactions=[
            [("MATCH (w:ProjectionWorkState {work_key:$work_key})", [
                {"work_key": corrupt["work_key"]},
            ])],
        ],
    )

    result = ProjectionLifecycleRepository(fake).pending(
        definition_id="scalar-state", limit=1,
    )

    assert [token.target.subject_id for token in result] == ["good-1"]
    assert len(fake.executed) == 2
    assert "(w.work_key IS NULL OR NOT w.work_key IN $seen_keys)" in fake.executed[1][0]
    assert fake.executed[1][1]["seen_keys"] == [corrupt["work_key"]]
    query, params = fake.transaction_history[0].executed[0]
    assert query.index("SET w.coordination_epoch") < query.index("WITH w")
    assert query.index("WITH w") < query.index("w.generation=$generation")
    assert params["work_key"] == corrupt["work_key"]
    assert params["generation"] == 2
    assert reason in params["reason"]


@pytest.mark.unit
def test_scoped_pending_never_quarantines_newer_generation_after_cas_race() -> None:
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    corrupt = _work_row(seed, _target("bad-2"), generation=2)
    corrupt["current_definition_version"] = 3
    good = _work_row(seed, _target("good-2"), generation=3)
    good["current_definition_version"] = 1
    fake = ScriptedNeo4j(
        direct=[
            ("MATCH (w:ProjectionWorkState)", [corrupt]),
            ("MATCH (w:ProjectionWorkState)", [good]),
        ],
        transactions=[
            [("MATCH (w:ProjectionWorkState {work_key:$work_key})", [])],
        ],
    )

    result = ProjectionLifecycleRepository(fake).pending(
        definition_id="scalar-state", limit=1,
    )

    assert [token.target.subject_id for token in result] == ["good-2"]
    assert fake.transaction_history[0].executed[0][1]["generation"] == 2


@pytest.mark.unit
def test_scoped_pending_quarantine_count_is_diagnostic_only() -> None:
    fake = ScriptedNeo4j(direct=[
        ("MATCH (w:ProjectionWorkState)", [{"quarantined": 4}]),
    ])
    lifecycle = ProjectionLifecycleRepository(fake)
    assert lifecycle.quarantined_pending_count(definition_id="scalar-state") == 4
    query, params = fake.executed[0]
    assert "w.quarantine_generation = w.generation" in query
    assert params["definition_id"] == "scalar-state"


@pytest.mark.unit
def test_commit_refuses_quarantined_generation_before_running_materializer() -> None:
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    target = _target("quarantined")
    row = _work_row(seed, target, generation=2, applied_generation=1)
    row["quarantine_generation"] = 2
    row["quarantine_definition_version"] = 1
    fake = ScriptedNeo4j(transactions=[[
        ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
        ("MATCH (w:ProjectionWorkState", [row]),
    ]])
    from menhir.domain.projection_lifecycle import ProjectionWorkToken

    token = ProjectionWorkToken(
        work_key=row["work_key"],
        definition_id="scalar-state",
        definition_version=1,
        target=target,
        generation=2,
        target_present=True,
        reason="assertion_written",
    )
    called = False

    def materializer(_tx: Neo4jTransaction, _token: Any) -> str:
        nonlocal called
        called = True
        return "unexpected"

    with pytest.raises(
        ProjectionLifecycleCorruptionError, match="quarantined projection work",
    ):
        ProjectionLifecycleRepository(fake).commit(
            token, derivation_id="blocked", materialize=materializer,
        )
    assert called is False


@pytest.mark.unit
def test_pending_fails_closed_if_work_version_disagrees_with_shared_current_version() -> None:
    target = _target()
    repository = ProjectionLifecycleRepository(ScriptedNeo4j())
    row = _work_row(repository, target, version=1, generation=2)
    row["current_definition_version"] = 2
    fake = ScriptedNeo4j(
        direct=[
            ("MATCH (w:ProjectionWorkState)", [row]),
        ]
    )

    with pytest.raises(ProjectionLifecycleCorruptionError):
        ProjectionLifecycleRepository(fake).pending(limit=10)


@pytest.mark.unit
@pytest.mark.parametrize(
    "field,value,coerced_target",
    [
        (
            "namespace",
            7,
            ProjectionTarget(namespace="7", subject_id="ent-1", key=("owned",)),
        ),
        (
            "subject_id",
            7,
            ProjectionTarget(namespace="tenant-a", subject_id="7", key=("owned",)),
        ),
        (
            "key",
            [7],
            ProjectionTarget(namespace="tenant-a", subject_id="ent-1", key=("7",)),
        ),
    ],
)
def test_pending_rejects_non_string_persisted_target_identity(
    field: str,
    value: object,
    coerced_target: ProjectionTarget,
) -> None:
    repository = ProjectionLifecycleRepository(ScriptedNeo4j())
    payload: dict[str, object] = {
        "namespace": "tenant-a",
        "subject_id": "ent-1",
        "key": ["owned"],
    }
    payload[field] = value
    row = _work_row(repository, coerced_target)
    row["target_json"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    fake = ScriptedNeo4j(direct=[("MATCH (w:ProjectionWorkState)", [row])])

    with pytest.raises(ProjectionLifecycleCorruptionError):
        ProjectionLifecycleRepository(fake).pending(limit=10)


@pytest.mark.unit
def test_stale_worker_is_rejected_before_materialization_callback() -> None:
    target = _target()
    repository = ProjectionLifecycleRepository(ScriptedNeo4j())
    token = _work_token(
        repository,
        target,
        generation=2,
    )
    current = _work_row(
        repository,
        target,
        generation=3,
        applied_generation=1,
    )
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
                ("MATCH (w:ProjectionWorkState", [current]),
            ]
        ]
    )
    called = False

    def materialize(_tx: Neo4jTransaction, _token: Any) -> str:
        nonlocal called
        called = True
        return "should-not-run"

    with pytest.raises(StaleProjectionWorkError):
        ProjectionLifecycleRepository(fake).commit(
            token,
            derivation_id="derive-2",
            materialize=materialize,
        )
    assert called is False


def _work_token(
    repository: ProjectionLifecycleRepository,
    target: ProjectionTarget,
    *,
    generation: int,
    target_present: bool = True,
):
    from menhir.domain.projection_lifecycle import ProjectionWorkToken

    return ProjectionWorkToken(
        work_key=repository.work_key("scalar-state", target),
        definition_id="scalar-state",
        definition_version=1,
        target=target,
        generation=generation,
        target_present=target_present,
        reason="assertion_written",
    )


@pytest.mark.unit
def test_commit_materializes_between_fence_and_exact_derivation_certificate() -> None:
    target = _target()
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    token = _work_token(seed, target, generation=2)
    persisted = _work_row(
        seed,
        target,
        generation=2,
        applied_generation=1,
    )
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
                ("MATCH (w:ProjectionWorkState", [persisted]),
                ("VIEW WRITE", [{"uuid": "view-2"}]),
                ("MERGE (r:ProjectionDerivationReceipt", [{
                    "projection_hash": "projection-hash-2",
                    "derivation_id": "derive-2",
                    "certified_generation": 2,
                }]),
            ]
        ]
    )

    def materialize(tx: Neo4jTransaction, work_token: Any) -> str:
        assert work_token is token
        tx.execute("VIEW WRITE", {"subject": work_token.target.subject_id})
        return "projection-hash-2"

    certificate = ProjectionLifecycleRepository(fake).commit(
        token,
        derivation_id="derive-2",
        materialize=materialize,
    )

    assert certificate.generation == 2
    assert certificate.projection_hash == "projection-hash-2"
    queries = [query for query, _params in fake.transaction_history[0].executed]
    assert queries.index("VIEW WRITE") < next(
        index
        for index, query in enumerate(queries)
        if "MERGE (r:ProjectionDerivationReceipt" in query
    )


@pytest.mark.unit
def test_already_completed_generation_never_replays_materializer() -> None:
    target = _target()
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    token = _work_token(seed, target, generation=2)
    persisted = _work_row(
        seed,
        target,
        generation=2,
        applied_generation=2,
    )
    fake = ScriptedNeo4j(
        transactions=[
            [
                ("MATCH (d:ProjectionDefinitionState", [{"current_version": 1}]),
                ("MATCH (w:ProjectionWorkState", [persisted]),
            ]
        ]
    )
    called = False

    def materialize(_tx: Neo4jTransaction, _token: Any) -> str:
        nonlocal called
        called = True
        return "hash"

    with pytest.raises(ProjectionWorkAlreadyCompletedError):
        ProjectionLifecycleRepository(fake).commit(
            token,
            derivation_id="derive-2",
            materialize=materialize,
        )
    assert called is False


def _freshness_row(
    repository: ProjectionLifecycleRepository,
    target: ProjectionTarget,
    *,
    projection_hash: str = "projection-hash-2",
) -> dict[str, Any]:
    work_key = repository.work_key("scalar-state", target)
    receipt_key = hashlib.sha256(f"{work_key}\0{2}".encode("utf-8")).hexdigest()
    return {
        "current_definition_version": 1,
        "work_definition_id": "scalar-state",
        "work_definition_version": 1,
        "target_json": _target_json(target),
        "work_generation": 2,
        "applied_generation": 2,
        "target_present": True,
        "certified_definition_version": 1,
        "certified_generation": 2,
        "certified_projection_hash": projection_hash,
        "certified_derivation_id": "derive-2",
        "certified_receipt_key": receipt_key,
        "receipt_key": receipt_key,
        "receipt_definition_id": "scalar-state",
        "receipt_definition_version": 1,
        "receipt_target_json": _target_json(target),
        "receipt_target_present": True,
        "receipt_generation": 2,
        "receipt_projection_hash": projection_hash,
        "receipt_derivation_id": "derive-2",
    }


@pytest.mark.unit
def test_freshness_requires_exact_current_projection_hash_and_receipt() -> None:
    target = _target()
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    fresh_fake = ScriptedNeo4j(
        direct=[
            ("OPTIONAL MATCH (d:ProjectionDefinitionState", [
                _freshness_row(seed, target)
            ]),
        ]
    )
    fresh = ProjectionLifecycleRepository(fresh_fake).assess_freshness(
        definition_id="scalar-state",
        target=target,
        current_projection_hash="projection-hash-2",
    )
    assert fresh.fresh is True
    assert fresh.reason == "certified_current"

    mismatch_fake = ScriptedNeo4j(
        direct=[
            ("OPTIONAL MATCH (d:ProjectionDefinitionState", [
                _freshness_row(seed, target)
            ]),
        ]
    )
    mismatch = ProjectionLifecycleRepository(mismatch_fake).assess_freshness(
        definition_id="scalar-state",
        target=target,
        current_projection_hash="different-installed-state",
    )
    assert mismatch.stale is True
    assert "projection_hash_not_certified" in mismatch.reason


@pytest.mark.unit
def test_empty_queue_does_not_imply_freshness_without_certificate() -> None:
    target = _target()
    seed = ProjectionLifecycleRepository(ScriptedNeo4j())
    row = _freshness_row(seed, target)
    row.update(
        {
            "certified_definition_version": None,
            "certified_generation": None,
            "certified_projection_hash": None,
            "certified_derivation_id": None,
            "certified_receipt_key": None,
            "receipt_key": None,
            "receipt_definition_id": None,
            "receipt_definition_version": None,
            "receipt_target_json": None,
            "receipt_target_present": None,
            "receipt_generation": None,
            "receipt_projection_hash": None,
            "receipt_derivation_id": None,
        }
    )
    fake = ScriptedNeo4j(
        direct=[
            ("MATCH (w:ProjectionWorkState)", []),
            ("OPTIONAL MATCH (d:ProjectionDefinitionState", [row]),
        ]
    )
    repository = ProjectionLifecycleRepository(fake)

    assert repository.pending() == ()
    assessment = repository.assess_freshness(
        definition_id="scalar-state",
        target=target,
        current_projection_hash="projection-hash-2",
    )

    assert assessment.stale is True
    assert "generation_not_certified" in assessment.reason
    assert "derivation_receipt_missing" in assessment.reason


class _RawRecord:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def data(self) -> dict[str, Any]:
        return dict(self._data)


class _RawResult:
    def __iter__(self):
        return iter([_RawRecord({"ok": 1})])


class _RawTx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.committed = False
        self.rolled_back = False

    def run(self, query: str, **params: Any) -> _RawResult:
        self.calls.append((query, params))
        return _RawResult()

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


class _Session:
    def __init__(self) -> None:
        self.raw_tx = _RawTx()

    def __enter__(self):
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def begin_transaction(self) -> _RawTx:
        return self.raw_tx


class _Driver:
    def __init__(self) -> None:
        self.session_obj = _Session()

    def session(self, *, database: str):
        assert database == "neo4j"
        return self.session_obj


@pytest.mark.unit
def test_execute_write_exposes_repository_compatible_transaction_adapter() -> None:
    repository = Neo4jRepository(
        uri="bolt://unused",
        database="neo4j",
        user="neo4j",
        password="unused",
    )
    driver = _Driver()
    repository._driver = driver  # type: ignore[assignment]

    rows = repository.execute_write(
        lambda tx: tx.execute("RETURN $value AS ok", {"value": 1})
    )

    assert rows == [{"ok": 1}]
    assert driver.session_obj.raw_tx.calls == [
        ("RETURN $value AS ok", {"value": 1})
    ]
    assert driver.session_obj.raw_tx.committed is True
    assert driver.session_obj.raw_tx.rolled_back is False


class _BoundedSession(_Session):
    timeout: float | None = None

    def begin_transaction(self, *, timeout: float | None = None) -> _RawTx:
        self.timeout = timeout
        return self.raw_tx


@pytest.mark.unit
@pytest.mark.parametrize("transaction_timeout", [None, 30.0, 5.0])
def test_explicit_transaction_honors_statement_budget(transaction_timeout: float | None) -> None:
    repository = Neo4jRepository(uri="bolt://unused", database="neo4j", user="neo4j", password="unused")
    driver = _Driver()
    session = _BoundedSession()
    driver.session_obj = session
    repository._driver = driver  # type: ignore[assignment]

    def work(tx: Neo4jTransaction) -> list[dict[str, Any]]:
        return tx.execute("RETURN $value AS ok", {"value": 1}, timeout_s=20)

    if transaction_timeout == 5:
        assert repository.execute_write(work, timeout_s=transaction_timeout) == [{"ok": 1}]
        assert session.raw_tx.calls == [("RETURN $value AS ok", {"value": 1})]
        assert session.raw_tx.committed
    else:
        with pytest.raises(ValueError, match="equal or narrower budget"):
            repository.execute_write(work, timeout_s=transaction_timeout)
        assert not session.raw_tx.calls
        assert session.raw_tx.rolled_back
        assert not session.raw_tx.committed
    assert session.timeout == transaction_timeout


@pytest.mark.unit
@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_explicit_transaction_rejects_invalid_timeouts(timeout: float) -> None:
    repository = Neo4jRepository(uri="bolt://unused", database="neo4j", user="neo4j", password="unused")
    driver = _Driver()
    repository._driver = driver  # type: ignore[assignment]
    with pytest.raises(ValueError, match="positive and finite"):
        repository.execute_write(lambda _tx: pytest.fail("must not start"), timeout_s=timeout)
    assert not driver.session_obj.raw_tx.calls
    assert not driver.session_obj.raw_tx.committed

    with pytest.raises(ValueError, match="positive and finite"):
        repository.execute_write(lambda tx: tx.execute("RETURN 1", timeout_s=timeout))
    assert not driver.session_obj.raw_tx.calls
    assert driver.session_obj.raw_tx.rolled_back


@pytest.mark.online
def test_projection_lifecycle_live_publish_dirty_commit_and_freshness(test_neo4j_repo) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    target = _target()

    publication = lifecycle.publish_definition(
        definition,
        semantic_hash="live-semantic-v1",
    )
    assert publication.changed is True

    token = lifecycle.dirty_targets(
        definition,
        [target],
        reason="live_assertion_written",
    )[0]

    installed_hash = hashlib.sha256(b"live-view-v1").hexdigest()

    def materialize(tx: Neo4jTransaction, work_token: Any) -> str:
        tx.execute(
            """
            MERGE (n:ProjectionLifecycleTestView {work_key:$work_key})
            SET n.installed_generation=$generation,
                n.target_present=$target_present
            RETURN n.work_key AS work_key
            """,
            {
                "work_key": work_token.work_key,
                "generation": work_token.generation,
                "target_present": work_token.target_present,
            },
        )
        return installed_hash

    certificate = lifecycle.commit(
        token,
        derivation_id="live-derive-1",
        materialize=materialize,
    )

    assert certificate.projection_hash == installed_hash
    assert lifecycle.pending() == ()
    assert lifecycle.assess_freshness(
        definition_id=definition.definition_id,
        target=target,
        current_projection_hash=installed_hash,
    ).fresh is True
    assert lifecycle.assess_freshness(
        definition_id=definition.definition_id,
        target=target,
        current_projection_hash=hashlib.sha256(b"tampered").hexdigest(),
    ).stale is True


@pytest.mark.online
def test_projection_lifecycle_live_stale_worker_cannot_install_view(test_neo4j_repo) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    target = _target()
    lifecycle.publish_definition(definition, semantic_hash="live-semantic-v1")

    stale = lifecycle.dirty_targets(definition, [target], reason="first")[0]
    current = lifecycle.dirty_targets(definition, [target], reason="second")[0]
    assert current.generation == stale.generation + 1

    called = False

    def materialize(tx: Neo4jTransaction, work_token: Any) -> str:
        nonlocal called
        called = True
        tx.execute(
            "CREATE (:ProjectionLifecycleTestView {work_key:$work_key})",
            {"work_key": work_token.work_key},
        )
        return "should-not-install"

    with pytest.raises(StaleProjectionWorkError):
        lifecycle.commit(
            stale,
            derivation_id="stale-derive",
            materialize=materialize,
        )

    assert called is False
    rows = test_neo4j_repo.execute(
        "MATCH (n:ProjectionLifecycleTestView) RETURN count(n) AS count"
    )
    assert rows == [{"count": 0}]


@pytest.mark.online
def test_projection_pending_scoped_query_skips_many_older_foreign_jobs(
    test_neo4j_repo,
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    other = replace(
        _definition(1),
        definition_id="other-synthetic-projection",
        output_view_kind="other_synthetic_state",
    )
    scalar = _definition(1)
    lifecycle.publish_definition(other, semantic_hash="other-synthetic-v1")
    lifecycle.publish_definition(scalar, semantic_hash="scalar-synthetic-v1")

    foreign = [_target(f"foreign-{i:03d}") for i in range(110)]
    lifecycle.dirty_targets(other, foreign, reason="foreign_jobs")
    scalar_token = lifecycle.dirty_targets(
        scalar, [_target("scalar-synthetic")], reason="scalar_job",
    )[0]

    # The generic first page is full of unrelated older work.
    assert all(
        token.definition_id == other.definition_id
        for token in lifecycle.pending(limit=10)
    )
    # The worker must see scalar work even at a one-item limit.
    assert lifecycle.pending(definition_id=scalar.definition_id, limit=1) == (
        scalar_token,
    )
    assert lifecycle.pending(definition_id=other.definition_id, limit=1)[0].definition_id == (
        other.definition_id
    )


@pytest.mark.online
def test_version_scoped_worker_leaves_mismatched_generations_pending(test_neo4j_repo) -> None:
    from menhir.services.projection_reconciliation import ProjectionReconciler

    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    current = _definition(2)
    lifecycle.publish_definition(current, semantic_hash="version-scope-v2")
    (older,) = lifecycle.dirty_targets(current, [_target("older")], reason="older")
    (ready,) = lifecycle.dirty_targets(current, [_target("ready")], reason="ready")
    # Model retained old work without using the existing bulk-restamping publisher.
    test_neo4j_repo.execute(
        """
        MATCH (w:ProjectionWorkState {work_key:$key})
        SET w.definition_version=1, w.dirty_at=datetime('2000-01-01T00:00:00Z')
        """,
        {"key": older.work_key},
    )

    def materialize(tx: Neo4jTransaction, token: ProjectionWorkToken) -> str:
        tx.execute(
            "CREATE (:ProjectionLifecycleTestView {work_key:$key})",
            {"key": token.work_key},
        )
        return "version-scoped-hash"

    stale_worker = ProjectionReconciler(lifecycle, _definition(1), materializer=materialize)
    current_worker = ProjectionReconciler(lifecycle, current, materializer=materialize)
    assert stale_worker.drain_pending(operation_id="stale", limit=1) == ()
    (committed,) = current_worker.drain_pending(operation_id="current", limit=1)
    assert committed.token == ready
    assert committed.certificate.projection_hash == "version-scoped-hash"
    assert current_worker.drain_pending(operation_id="repeat", limit=1) == ()
    assert test_neo4j_repo.execute(
        "MATCH (v:ProjectionLifecycleTestView) RETURN v.work_key AS key",
    ) == [{"key": ready.work_key}]
    assert test_neo4j_repo.execute(
        """
        MATCH (w:ProjectionWorkState {work_key:$key})
        RETURN w.definition_version AS version, w.generation AS generation,
               coalesce(w.applied_generation,0) AS applied,
               w.quarantine_generation AS quarantine
        """,
        {"key": older.work_key},
    ) == [{"version": 1, "generation": older.generation, "applied": 0, "quarantine": None}]


@pytest.mark.online
def test_scoped_pending_live_quarantines_full_bad_page_without_starving_valid_work(
    test_neo4j_repo,
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    lifecycle.publish_definition(definition, semantic_hash="quarantine-batch-v1")
    corrupt = lifecycle.dirty_targets(
        definition, [_target(f"invalid-{i:03d}") for i in range(36)],
        reason="first_page",
    )
    good = lifecycle.dirty_targets(
        definition, [_target("last-valid")], reason="later",
    )[0]
    test_neo4j_repo.execute(
        """
        MATCH (w:ProjectionWorkState)
        WHERE w.work_key IN $keys
        SET w.definition_version=99
        """,
        {"keys": [token.work_key for token in corrupt]},
    )

    assert lifecycle.pending(definition_id=definition.definition_id, limit=1) == (good,)
    assert lifecycle.quarantined_pending_count(definition_id=definition.definition_id) == 36
    assert lifecycle.pending(definition_id=definition.definition_id, limit=1) == (good,)


@pytest.mark.online
def test_scoped_pending_detects_keyless_work_after_a_full_page(test_neo4j_repo) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    lifecycle.publish_definition(definition, semantic_hash="quarantine-keyless-v1")
    lifecycle.dirty_targets(
        definition, [_target(f"keyless-prefix-{i:03d}") for i in range(32)], reason="first_page",
    )
    test_neo4j_repo.execute(
        """
        MATCH (w:ProjectionWorkState {definition_id:$definition_id})
        SET w.definition_version=99
        WITH count(w) AS updated
        CREATE (:ProjectionWorkState {
            definition_id:$definition_id, generation:1, dirty_at:datetime() + duration('PT1H')
        })
        """,
        {"definition_id": definition.definition_id},
    )

    with pytest.raises(ProjectionLifecycleCorruptionError, match="no usable work_key"):
        lifecycle.pending(definition_id=definition.definition_id, limit=1)
    assert lifecycle.quarantined_pending_count(definition_id=definition.definition_id) == 32


@pytest.mark.online
@pytest.mark.parametrize("corruption", [
    {"definition_version": 99},
    {"definition_version": float("inf")},
    {"definition_version": float("nan")},
    {"target_json": "{invalid-json"},
])
def test_quarantined_work_reactivates_when_new_generation_is_dirtied(
    test_neo4j_repo, corruption: dict[str, Any],
) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    lifecycle.publish_definition(definition, semantic_hash="quarantine-retry-v1")
    original = lifecycle.dirty_targets(
        definition, [_target("quarantine-retry")], reason="first",
    )[0]

    test_neo4j_repo.execute(
        """
        MATCH (w:ProjectionWorkState {work_key:$work_key})
        SET w += $corruption
        """,
        {"work_key": original.work_key, "corruption": corruption},
    )
    assert lifecycle.pending(definition_id=definition.definition_id, limit=1) == ()
    assert lifecycle.quarantined_pending_count(definition_id=definition.definition_id) == 1
    assert lifecycle.pending(definition_id=definition.definition_id, limit=1) == ()

    # A legitimate re-dirty replaces the bad version, increments the generation,
    # and must not inherit the earlier generation's quarantine.
    renewed = lifecycle.dirty_targets(
        definition, [_target("quarantine-retry")], reason="fixed",
    )[0]
    assert renewed.generation == original.generation + 1
    assert lifecycle.quarantined_pending_count(definition_id=definition.definition_id) == 0
    assert lifecycle.pending(definition_id=definition.definition_id, limit=1) == (renewed,)


@pytest.mark.online
def test_projection_lifecycle_live_definition_bump_preserves_pending_work(test_neo4j_repo) -> None:
    from menhir.infrastructure.realization_coverage_repository import RealizationLifecycleRepository

    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    v1 = _definition(1)
    target = _target()
    lifecycle.publish_definition(v1, semantic_hash="live-semantic-v1")
    old = lifecycle.dirty_targets(v1, [target], reason="v1-work")[0]

    v2 = _definition(2)
    publication = lifecycle.publish_definition(v2, semantic_hash="live-semantic-v2")
    assert publication.changed
    assert publication.invalidated_targets == 0
    assert not lifecycle.publish_definition(v2, semantic_hash="live-semantic-v2").changed
    assert lifecycle.pending() == (old,)
    assert lifecycle.pending(definition_id=v2.definition_id) == (old,)
    lifecycle._quarantine_pending_generation(
        _work_row(lifecycle, target, version=1, generation=old.generation),
        reason="scan raced publication",
    )
    assert lifecycle.quarantined_pending_count(definition_id=v2.definition_id) == 0
    assert RealizationLifecycleRepository(test_neo4j_repo).targets_for_definition(v2.definition_id) == (old,)
    freshness = lifecycle.assess_freshness(
        definition_id=v2.definition_id, target=target, current_projection_hash="old-hash",
    )
    assert freshness.stale and freshness.reason == "version_review_required"

    with pytest.raises(StaleProjectionDefinitionError):
        lifecycle.commit(
            old,
            derivation_id="old-worker",
            materialize=lambda _tx, _token: "old-hash",
        )
    assert lifecycle.pending(definition_id=v2.definition_id, definition_version=1) == ()
    assert lifecycle.pending(definition_id=v2.definition_id, definition_version=2) == ()

    healthy = _target("new-v2-target")
    with pytest.raises(StaleProjectionWorkError, match="requires version review"):
        lifecycle.dirty_targets(v2, [target, healthy], reason="re-dirty")
    with pytest.raises(StaleProjectionWorkError, match="requires version review"):
        lifecycle.retire_targets(v2, [target], reason="retire")
    with pytest.raises(StaleProjectionWorkError, match="requires version review"):
        lifecycle.reconcile_all_targets(v2, [healthy])
    assert lifecycle.pending() == (old,)

    (new,) = lifecycle.reconcile_all_targets(v2, [target, healthy])
    assert new.target == healthy
    assert lifecycle.pending(definition_id=v2.definition_id, definition_version=2, limit=1) == (new,)

    v3 = _definition(3)
    assert lifecycle.publish_definition(v3, semantic_hash="live-semantic-v3").invalidated_targets == 0
    assert set(lifecycle.pending(definition_id=v3.definition_id)) == {old, new}
    assert lifecycle.pending(definition_id=v3.definition_id, definition_version=3) == ()

    test_neo4j_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key:$key}) SET w.target_json='{'",
        {"key": old.work_key},
    )
    assert lifecycle.pending(definition_id=v3.definition_id) == (new,)
    assert lifecycle.quarantined_pending_count(definition_id=v3.definition_id) == 1


@pytest.mark.online
def test_live_migrate_and_retire_exact_retained_work(test_neo4j_repo) -> None:
    from menhir.services.projection_reconciliation import ProjectionReconciler

    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    v1, v2, v3 = (_definition(version) for version in (1, 2, 3))
    lifecycle.publish_definition(v1, semantic_hash="resolve-v1")
    (present, retiring, untouched) = lifecycle.dirty_targets(
        v1, [_target("migrate"), _target("retire"), _target("untouched")], reason="old-work",
    )
    (absent,) = lifecycle.retire_targets(v1, [_target("previously-absent")], reason="old-removal")
    (quarantined,) = lifecycle.dirty_targets(v1, [_target("quarantined")], reason="old-work")
    lifecycle.publish_definition(v2, semantic_hash="resolve-v2")
    quarantined_snapshot = _work_row(lifecycle, quarantined.target, generation=quarantined.generation)
    lifecycle._quarantine_pending_generation(
        {**quarantined_snapshot, "retained_for_review": True}, reason="requires corruption repair",
    )

    with pytest.raises(StaleProjectionDefinitionError):
        lifecycle.migrate_retained_work(v3, present, reason="unpublished")
    with pytest.raises(ValueError, match="same projection definition"):
        lifecycle.retire_retained_work(replace(v2, definition_id="different"), present, reason="wrong-definition")
    with pytest.raises(StaleProjectionWorkError, match="no longer eligible"):
        lifecycle.migrate_retained_work(v2, quarantined, reason="requires prior repair")
    with pytest.raises(StaleProjectionWorkError, match="no longer eligible"):
        lifecycle.migrate_retained_work(v2, replace(present, generation=present.generation + 1), reason="wrong")
    with pytest.raises(StaleProjectionWorkError, match="disagrees"):
        lifecycle.retire_retained_work(
            v2, replace(present, target=replace(present.target, namespace="tenant-b")), reason="wrong-target",
        )
    assert set(lifecycle.pending()) == {present, retiring, absent, untouched, quarantined}

    migrated = lifecycle.migrate_retained_work(v2, present, reason="keep under v2")
    migrated_absence = lifecycle.migrate_retained_work(v2, absent, reason="keep absence under v2")
    retired = lifecycle.retire_retained_work(v2, retiring, reason="remove obsolete target")
    for old, new, expected_present in (
        (present, migrated, True),
        (absent, migrated_absence, False),
        (retiring, retired, False),
    ):
        assert (new.work_key, new.target) == (old.work_key, old.target)
        assert (new.definition_version, new.generation) == (v2.version, old.generation + 1)
        assert new.target_present is expected_present
    with pytest.raises(StaleProjectionWorkError, match="no longer eligible"):
        lifecycle.retire_retained_work(v2, present, reason="replayed resolution")

    test_neo4j_repo.execute(
        "CREATE (:ProjectionMigrationTestView {work_key:$work_key})", {"work_key": retiring.work_key},
    )

    def materialize(tx: Neo4jTransaction, token: ProjectionWorkToken) -> str:
        if token.target_present:
            tx.execute(
                "CREATE (:ProjectionMigrationTestView {work_key:$work_key})", {"work_key": token.work_key},
            )
        else:
            tx.execute(
                "MATCH (v:ProjectionMigrationTestView {work_key:$work_key}) DELETE v", {"work_key": token.work_key},
            )
        return f"applied-{token.target_present}"

    worker = ProjectionReconciler(lifecycle, v2, materializer=materialize)
    results = worker.drain_pending(operation_id="post-upgrade")
    assert {result.token for result in results} == {migrated, migrated_absence, retired}
    assert all(result.certificate.target_present is result.token.target_present for result in results)
    assert test_neo4j_repo.execute(
        "MATCH (v:ProjectionMigrationTestView) RETURN v.work_key AS work_key",
    ) == [{"work_key": migrated.work_key}]
    assert set(lifecycle.pending()) == {untouched, quarantined}


@pytest.mark.online
def test_projection_lifecycle_live_reconcile_marks_removed_targets_as_work(test_neo4j_repo) -> None:
    lifecycle = ProjectionLifecycleRepository(test_neo4j_repo)
    lifecycle.activate()
    definition = _definition(1)
    lifecycle.publish_definition(definition, semantic_hash="live-semantic-v1")
    target_a = _target("ent-a")
    target_b = _target("ent-b")

    initial = lifecycle.reconcile_all_targets(definition, [target_a, target_b])
    assert len(initial) == 2
    assert all(token.target_present for token in initial)

    for token in initial:
        lifecycle.commit(
            token,
            derivation_id=f"initial-{token.target.subject_id}",
            materialize=lambda _tx, work: hashlib.sha256(
                f"present:{work.target.subject_id}".encode("utf-8")
            ).hexdigest(),
        )

    changed = lifecycle.reconcile_all_targets(definition, [target_b])
    assert len(changed) == 1
    retired = changed[0]
    assert retired.target == target_a
    assert retired.target_present is False
    assert lifecycle.pending() == (retired,)


def test_falkor_pending_skips_corrupt_page_and_preserves_diagnostics() -> None:
    from unittest.mock import Mock

    from menhir.infrastructure.falkor_backend.projection_lifecycle import FalkorProjectionLifecycleRepository

    store = Mock()
    repo = FalkorProjectionLifecycleRepository(store)
    good = dict(_work_row(repo, _target()), current_definition_version=1)
    bad = dict(good, work_key="broken", target_json="{")
    store.execute.side_effect = [[bad], [], [good], [bad]]
    token, = repo.pending(definition_id="scalar-state", limit=1)
    assert token.target == _target()
    quarantine = store.execute.call_args_list[1]
    assert "SET w.quarantine_generation" in quarantine.args[0]
    assert quarantine.kwargs["params"]["generation"] == bad["generation"]
    assert store.execute.call_args_list[2].args[1]["seen_keys"] == ["broken"]
    with pytest.raises(ProjectionLifecycleCorruptionError):
        repo.pending()


@pytest.mark.parametrize("change, reason", [
    ({"receipt_derivation_id": "other"}, "derivation_receipt_id_mismatch"),
    ({"receipt_definition_id": "other"}, "derivation_receipt_definition_mismatch"),
    ({"receipt_generation": 1}, "derivation_receipt_generation_mismatch"),
    ({"receipt_target_json": "{}"}, "derivation_receipt_target_mismatch"),
    ({"receipt_target_present": False}, "derivation_receipt_presence_mismatch"),
    ({"receipt_definition_version": 2}, "derivation_receipt_version_mismatch"),
    ({"current_definition_version": 2, "retained_for_review": True, "applied_generation": 1},
     "version_review_required"),
])
def test_falkor_freshness_checks_receipt_and_review(change, reason) -> None:
    from unittest.mock import Mock

    from menhir.infrastructure.falkor_backend.projection_lifecycle import FalkorProjectionLifecycleRepository

    store = Mock()
    repo = FalkorProjectionLifecycleRepository(store)
    store.execute.return_value = [{**_freshness_row(repo, _target()), **change}]
    assessment = repo.assess_freshness(
        definition_id="scalar-state", target=_target(), current_projection_hash="projection-hash-2",
    )
    assert assessment.state == "stale"
    assert reason in assessment.reason


@pytest.mark.parametrize("override", [None, 5.0])
def test_falkor_commit_budget_covers_materialization(monkeypatch, override) -> None:
    from unittest.mock import MagicMock

    from menhir.infrastructure.falkor_backend.projection_lifecycle import FalkorProjectionLifecycleRepository
    from menhir.infrastructure.projection_lifecycle_repository_encoding import _work_token_from_row

    store = MagicMock()
    repo = FalkorProjectionLifecycleRepository(store, commit_timeout_s=10)
    work = _work_row(repo, _target())
    token = _work_token_from_row(work)
    store.execute.side_effect = [[{"current_version": 1}], [work], [], [{"projection_hash": "ok", "derivation_id": "d"}]]
    now = [100.0]
    monkeypatch.setattr("menhir.infrastructure.falkor_backend.projection_lifecycle_pending.monotonic",
                        lambda: now[0], raising=False)

    def materialize(tx, token):
        now[0] += 6
        return "ok"

    def commit():
        return repo.commit(token, derivation_id="d", materialize=materialize, timeout_s=override)

    if override is None:
        assert commit().projection_hash == "ok"
        assert store.execute.call_args.kwargs["timeout_s"] == 4
    else:
        with pytest.raises(TimeoutError):
            commit()
        assert store.execute.call_count == 3


def test_projection_fence_deadline_releases_partially_acquired_locks() -> None:
    from time import monotonic

    from menhir.infrastructure.falkor import NamespaceFenceLocks

    locks = NamespaceFenceLocks()
    with locks.hold(["b"]):
        with pytest.raises(TimeoutError), locks.hold(["a", "b"], deadline=monotonic()):
            pytest.fail("contended lock was acquired")
        with locks.hold(["a"], deadline=monotonic() + 1):
            pass
