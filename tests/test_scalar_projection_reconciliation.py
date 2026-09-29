from __future__ import annotations

import hashlib
from typing import Any

import pytest

from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate,
    ProjectionWorkToken,
)
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION
from menhir.services.scalar_projection_reconciliation import (
    ScalarProjectionReconciler,
    ScalarProjectionReconciliation,
)


class _FakeLifecycle:
    def __init__(self) -> None:
        self.generation = 0
        self.dirty_calls: list[tuple[Any, tuple[Any, ...], str]] = []
        self.commit_calls: list[tuple[ProjectionWorkToken, str]] = []
        self.pending_tokens: list[ProjectionWorkToken] = []
        self.pending_calls: list[tuple[int, str | None]] = []
        self.fail_work_key: str | None = None

    def dirty_targets(self, definition: Any, targets: Any, *, reason: str):
        targets = tuple(targets)
        self.dirty_calls.append((definition, targets, reason))
        tokens = []
        for target in targets:
            self.generation += 1
            token = ProjectionWorkToken(
                work_key=f"work-{self.generation}",
                definition_id=definition.definition_id,
                definition_version=definition.version,
                target=target,
                generation=self.generation,
                target_present=True,
                reason=reason,
            )
            tokens.append(token)
            self.pending_tokens.append(token)
        return tuple(tokens)

    def commit(self, token: ProjectionWorkToken, *, derivation_id: str, materialize: Any):
        self.commit_calls.append((token, derivation_id))
        if token.work_key == self.fail_work_key:
            raise RuntimeError("materialization failed")
        projection_hash = materialize(object(), token)
        self.pending_tokens.remove(token)
        return ProjectionFreshnessCertificate(
            definition_id=token.definition_id,
            definition_version=token.definition_version,
            target=token.target,
            generation=token.generation,
            target_present=token.target_present,
            projection_hash=projection_hash,
            derivation_id=derivation_id,
        )

    def pending(self, *, limit: int = 100, definition_id: str | None = None):
        self.pending_calls.append((limit, definition_id))
        if definition_id is None:
            return tuple(self.pending_tokens[:limit])
        return tuple(
            token for token in self.pending_tokens if token.definition_id == definition_id
        )[:limit]


class _Materializer:
    def __init__(self) -> None:
        self.tokens: list[ProjectionWorkToken] = []

    def __call__(self, _tx: Any, token: ProjectionWorkToken) -> str:
        self.tokens.append(token)
        return f"hash-{token.work_key}"


def _row(*, attribute: str = "height", namespace: str | None = "alpha") -> dict[str, Any]:
    return {
        "assertion_id": f"a-{attribute}",
        "subject_uuid": "entity-1",
        "namespace": namespace,
        "attribute": attribute,
        "scope": "",
        "value_kind": "number",
        "unit": "cm",
        "operation": "absolute",
    }


def test_reconcile_assertions_dirties_unique_exact_slots_then_certifies() -> None:
    lifecycle = _FakeLifecycle()
    materializer = _Materializer()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=materializer)

    result = reconciler.reconcile_assertions(
        [_row(), _row(), _row(attribute="weight")],
        operation_id="ingest-42",
    )

    assert len(lifecycle.dirty_calls) == 1
    definition, targets, reason = lifecycle.dirty_calls[0]
    assert definition is SCALAR_STATE_PROJECTION
    assert reason == "typed_scalar_mutation"
    assert [target.key[0] for target in targets] == ["height", "weight"]
    assert len(result) == 2
    assert materializer.tokens == [item.token for item in result]
    assert all(item.certificate.target == item.token.target for item in result)
    assert lifecycle.pending_tokens == []


def test_failed_materialization_leaves_generation_pending_for_recovery() -> None:
    lifecycle = _FakeLifecycle()
    materializer = _Materializer()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=materializer)
    tokens = reconciler.dirty_assertions([_row()])
    lifecycle.fail_work_key = tokens[0].work_key

    with pytest.raises(RuntimeError, match="materialization failed"):
        reconciler.commit_tokens(tokens, operation_id="ingest-43")

    assert lifecycle.pending_tokens == [tokens[0]]

    lifecycle.fail_work_key = None
    recovered = reconciler.drain_pending(operation_id="repair-1")
    assert [item.token for item in recovered] == [tokens[0]]
    assert lifecycle.pending_tokens == []


def test_drain_pending_ignores_other_projection_definitions() -> None:
    lifecycle = _FakeLifecycle()
    materializer = _Materializer()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=materializer)
    scalar = reconciler.dirty_assertions([_row()])[0]
    other = ProjectionWorkToken(
        work_key="other-work",
        definition_id="other.projection",
        definition_version=1,
        target=scalar.target,
        generation=1,
        target_present=True,
        reason="other",
    )
    lifecycle.pending_tokens.append(other)

    recovered = reconciler.drain_pending(operation_id="repair-2")

    assert [item.token for item in recovered] == [scalar]
    assert lifecycle.pending_tokens == [other]
    assert lifecycle.pending_calls == [
        (100, SCALAR_STATE_PROJECTION.definition_id),
    ]


def test_drain_pending_recovers_scalar_behind_more_than_limit_foreign_tokens() -> None:
    lifecycle = _FakeLifecycle()
    materializer = _Materializer()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=materializer)
    scalar = reconciler.dirty_assertions([_row()])[0]
    foreign = ProjectionWorkToken(
        work_key="other-work",
        definition_id="other.projection",
        definition_version=1,
        target=scalar.target,
        generation=1,
        target_present=True,
        reason="other",
    )
    lifecycle.pending_tokens = [foreign] * 5 + [scalar]

    recovered = reconciler.drain_pending(operation_id="repair-3", limit=2)

    assert [item.token for item in recovered] == [scalar]
    assert lifecycle.pending_tokens == [foreign] * 5
    assert lifecycle.pending_calls == [
        (2, SCALAR_STATE_PROJECTION.definition_id),
    ]


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, None])
def test_drain_pending_validates_limit_before_pending_read(limit) -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())

    with pytest.raises(ValueError, match="limit"):
        reconciler.drain_pending(operation_id="op", limit=limit)  # type: ignore[arg-type]

    assert lifecycle.pending_calls == []
    assert lifecycle.commit_calls == []


class _LegacyPendingLifecycle(_FakeLifecycle):
    def pending(self, *, limit: int = 100):  # type: ignore[override]
        self.pending_calls.append((limit, None))
        return tuple(self.pending_tokens[:limit])


def test_legacy_pending_adapter_without_keyword_fails_loudly_without_global_fallback() -> None:
    lifecycle = _LegacyPendingLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    reconciler.dirty_assertions([_row()])

    with pytest.raises(TypeError):
        reconciler.drain_pending(operation_id="repair-4")

    assert lifecycle.commit_calls == []
    assert len(lifecycle.pending_tokens) == 1
    assert lifecycle.pending_tokens[0].definition_id == SCALAR_STATE_PROJECTION.definition_id


def test_derivation_id_is_stable_for_same_operation_and_generation() -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    token = reconciler.dirty_assertions([_row(namespace=None)])[0]

    first = reconciler.commit_tokens([token], operation_id="same-op")[0]
    # Reinsert the same generation to model an idempotent certification replay in a repository fake.
    lifecycle.pending_tokens.append(token)
    second = reconciler.commit_tokens([token], operation_id="same-op")[0]

    assert first.certificate.derivation_id == second.certificate.derivation_id


def test_scalar_commit_uses_legacy_derivation_hash_format() -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    token = reconciler.dirty_assertions([_row()])[0]

    expected = hashlib.sha256(
        f"scalar-reconcile-v1\0ingest-42\0{token.work_key}\0{token.generation}".encode("utf-8")
    ).hexdigest()
    result = reconciler.commit_tokens([token], operation_id="ingest-42")

    assert result[0].certificate.derivation_id == expected


def test_scalar_reconciler_rejects_foreign_definitions_and_versions() -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    scalar = reconciler.dirty_assertions([_row()])[0]
    other_definition = ProjectionWorkToken(
        work_key="other-work",
        definition_id="other.projection",
        definition_version=1,
        target=scalar.target,
        generation=1,
        target_present=True,
        reason="other",
    )
    wrong_version = ProjectionWorkToken(
        work_key="version-work",
        definition_id=SCALAR_STATE_PROJECTION.definition_id,
        definition_version=SCALAR_STATE_PROJECTION.version + 1,
        target=scalar.target,
        generation=1,
        target_present=True,
        reason="version",
    )

    with pytest.raises(ValueError, match="unknown projection definition"):
        reconciler.commit_tokens([other_definition], operation_id="op-1")
    with pytest.raises(ValueError, match="version"):
        reconciler.commit_tokens([wrong_version], operation_id="op-1")

    assert lifecycle.commit_calls == []


def test_scalar_results_are_scalar_reconciliations() -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    token = reconciler.dirty_assertions([_row()])[0]

    result = reconciler.commit_tokens([token], operation_id="op-1")

    assert isinstance(result[0], ScalarProjectionReconciliation)
    assert isinstance(result[0].token, ProjectionWorkToken)


@pytest.mark.parametrize("operation_id", [None, "", "   ", 4])
def test_invalid_operation_does_not_dirty_assertions(operation_id) -> None:
    lifecycle = _FakeLifecycle()
    reconciler = ScalarProjectionReconciler(lifecycle, materializer=_Materializer())
    with pytest.raises(ValueError, match="operation_id"):
        reconciler.reconcile_assertions([_row()], operation_id=operation_id)
    assert lifecycle.dirty_calls == []
    assert lifecycle.commit_calls == []
