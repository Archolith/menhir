from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from menhir.domain.projection import (
    ProjectionDefinition,
    ProjectionMaterialization,
    ProjectionRegistry,
    ProjectionTarget,
)
from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate,
    ProjectionWorkToken,
)
from menhir.services import projection_reconciliation
from menhir.services.projection_reconciliation import (
    ProjectionDrainBatch,
    ProjectionReconciler,
    ProjectionReconciliation,
    ProjectionReconciliationFailure,
)


def _definition(definition_id: str, version: int = 1) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id=definition_id,
        version=version,
        input_assertion_types=frozenset({f"{definition_id}.input"}),
        output_view_kind=f"{definition_id}.view",
        assertion_id_resolver=lambda assertion: str(assertion["assertion_id"]),
        assertion_type_resolver=lambda assertion: f"{definition_id}.input",
        target_resolver=lambda assertion: ProjectionTarget(subject_id=str(assertion["subject"])),
        fold=lambda target, assertions, as_of: _outcome(target),
    )


def _outcome(target: ProjectionTarget) -> ProjectionMaterialization:
    return ProjectionMaterialization(
        target=target,
        view_kind="generic.view",
        payload=None,
        contributor_ids=("a-1",),
    )


def _noop_materializer(_tx: Any, _token: ProjectionWorkToken) -> str:
    return "hash"


class _FakeLifecycle:
    def __init__(self) -> None:
        self.commit_calls: list[tuple[ProjectionWorkToken, str]] = []
        self.pending_calls: list[int] = []
        self.pending_scopes: list[str | None] = []
        self.pending_tokens: list[ProjectionWorkToken] = []
        self.fail_work_keys: set[str] = set()

    def commit(self, token: ProjectionWorkToken, *, derivation_id: str, materialize: Any):
        self.commit_calls.append((token, derivation_id))
        if token.work_key in self.fail_work_keys:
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
        self.pending_calls.append(limit)
        self.pending_scopes.append(definition_id)
        if definition_id is None:
            return tuple(self.pending_tokens[:limit])
        return tuple(token for token in self.pending_tokens if token.definition_id == definition_id)[
            :limit
        ]


class _RecordingMaterializer:
    def __init__(self, name: str) -> None:
        self.name = name
        self.tokens: list[ProjectionWorkToken] = []

    def __call__(self, _tx: Any, token: ProjectionWorkToken) -> str:
        self.tokens.append(token)
        return f"hash-{self.name}-{token.work_key}"


def _token(
    definition: ProjectionDefinition,
    *,
    work_key: str = "work-1",
    generation: int = 1,
    definition_version: int | None = None,
) -> ProjectionWorkToken:
    return ProjectionWorkToken(
        work_key=work_key,
        definition_id=definition.definition_id,
        definition_version=definition.version if definition_version is None else definition_version,
        target=ProjectionTarget(subject_id="entity-1"),
        generation=generation,
        target_present=True,
        reason="test",
    )


def test_two_definitions_select_distinct_materializers() -> None:
    lifecycle = _FakeLifecycle()
    first = _definition("alpha.projection")
    second = _definition("beta.projection")
    alpha = _RecordingMaterializer("alpha")
    beta = _RecordingMaterializer("beta")
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((first, second)),
        materializers={"alpha.projection": alpha, "beta.projection": beta},
    )
    tokens = (_token(first), _token(second, work_key="work-2"))
    lifecycle.pending_tokens = list(tokens)

    result = reconciler.commit_tokens(tokens, operation_id="op-1")

    assert [item.token for item in result] == list(tokens)
    assert alpha.tokens == [tokens[0]]
    assert beta.tokens == [tokens[1]]
    assert lifecycle.commit_calls == [
        (tokens[0], result[0].certificate.derivation_id),
        (tokens[1], result[1].certificate.derivation_id),
    ]


def test_materializer_mapping_is_copied_and_bad_entries_rejected() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha.projection")
    registry = ProjectionRegistry((definition,))
    materializers: dict[str, Any] = {"alpha.projection": _RecordingMaterializer("alpha")}
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=registry,
        materializers=materializers,
    )
    materializers.clear()

    lifecycle.pending_tokens = [_token(definition)]
    assert reconciler.commit_tokens([_token(definition)], operation_id="op-1")

    with pytest.raises(ValueError, match="unknown definition"):
        ProjectionReconciler(lifecycle, registry=registry, materializers={"ghost": _noop_materializer})
    with pytest.raises(TypeError, match="must be callable"):
        ProjectionReconciler(
            lifecycle,
            registry=registry,
            materializers={"alpha.projection": "not-callable"},
        )
    with pytest.raises(TypeError, match="ProjectionRegistry"):
        ProjectionReconciler(lifecycle, registry=object(), materializers={})  # type: ignore[arg-type]


def test_invalid_token_fails_before_any_commit() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha.projection")
    other = _definition("beta.projection")
    unsupported = _definition("gamma.projection")
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((definition, other)),
        materializers={"alpha.projection": _RecordingMaterializer("alpha")},
    )

    with pytest.raises(ValueError, match="unknown projection definition"):
        reconciler.commit_tokens([_token(unsupported)], operation_id="op-1")
    with pytest.raises(ValueError, match="version"):
        reconciler.commit_tokens(
            [_token(definition, definition_version=definition.version + 1)],
            operation_id="op-1",
        )
    with pytest.raises(ValueError, match="no materializer"):
        reconciler.commit_tokens([_token(other)], operation_id="op-1")
    with pytest.raises(TypeError, match="ProjectionWorkToken"):
        reconciler.commit_tokens(["not-a-token"], operation_id="op-1")

    assert lifecycle.commit_calls == []
    assert lifecycle.pending_tokens == []


def test_certificate_mismatch_is_rejected() -> None:
    definition = _definition("alpha.projection")
    token = _token(definition)
    certificate = ProjectionFreshnessCertificate(
        definition_id=definition.definition_id,
        definition_version=definition.version,
        target=token.target,
        generation=token.generation + 1,
        target_present=True,
        projection_hash="hash",
        derivation_id="derivation",
    )

    with pytest.raises(ValueError, match="generation does not match"):
        ProjectionReconciliation(token, certificate)


def test_default_derivation_ids_are_stable_and_version_separated() -> None:
    lifecycle = _FakeLifecycle()
    definition_v1 = _definition("alpha.projection", version=1)
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((definition_v1,)),
        materializers={"alpha.projection": _RecordingMaterializer("alpha")},
    )
    token_v1 = _token(definition_v1, generation=3)

    lifecycle.pending_tokens = [token_v1]
    first = reconciler.commit_tokens([token_v1], operation_id="op-1")[0]
    expected = hashlib.sha256(
        json.dumps(
            {
                "algorithm": "projection-reconcile-v1",
                "definition_id": "alpha.projection",
                "definition_version": 1,
                "generation": 3,
                "operation_id": "op-1",
                "work_key": "work-1",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    assert first.certificate.derivation_id == expected

    same_op_other_token = _token(definition_v1, work_key="work-2", generation=3)
    token_v2 = ProjectionWorkToken(
        work_key="work-1",
        definition_id="alpha.projection",
        definition_version=2,
        target=token_v1.target,
        generation=3,
        target_present=True,
        reason="test",
    )

    assert (
        projection_reconciliation._default_derivation_id("op-1", same_op_other_token)
        != first.certificate.derivation_id
    )
    assert (
        projection_reconciliation._default_derivation_id("op-1", token_v2)
        != first.certificate.derivation_id
    )
    assert projection_reconciliation._default_derivation_id(
        "op-1", token_v1
    ) == projection_reconciliation._default_derivation_id("op-1", token_v1)


def test_recovery_records_failures_and_continues_without_redirtying() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha.projection")
    unsupported = _definition("gamma.projection")
    materializer = _RecordingMaterializer("alpha")
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((definition, unsupported)),
        materializers={"alpha.projection": materializer},
    )
    failing = _token(definition, work_key="work-fail")
    unsupported_token = _token(unsupported, work_key="work-unsupported")
    succeeding = _token(definition, work_key="work-ok")
    lifecycle.pending_tokens = [failing, unsupported_token, succeeding]
    lifecycle.fail_work_keys = {failing.work_key}

    batch = reconciler.drain_pending(operation_id="repair-1", limit=3)

    assert isinstance(batch, ProjectionDrainBatch)
    assert [item.token for item in batch.reconciled] == [succeeding]
    assert [failure.token for failure in batch.failures] == [failing, unsupported_token]
    assert isinstance(batch.failures[0], ProjectionReconciliationFailure)
    assert "materialization failed" in batch.failures[0].error
    assert "no materializer" in batch.failures[1].error
    assert lifecycle.pending_tokens == [failing, unsupported_token]
    assert materializer.tokens == [succeeding]


def test_drain_validates_arguments_before_reading_pending() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha.projection")
    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((definition,)),
        materializers={"alpha.projection": _RecordingMaterializer("alpha")},
    )

    with pytest.raises(ValueError, match="operation_id"):
        reconciler.drain_pending(operation_id="   ")
    with pytest.raises(ValueError, match="limit"):
        reconciler.drain_pending(operation_id="op-1", limit=0)

    assert lifecycle.pending_calls == []


def test_fatal_interrupt_propagates_and_is_not_recorded() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha.projection")

    def interrupting_materializer(_tx: Any, token: ProjectionWorkToken) -> str:
        raise KeyboardInterrupt

    reconciler = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry((definition,)),
        materializers={"alpha.projection": interrupting_materializer},
    )
    token = _token(definition)
    lifecycle.pending_tokens = [token]

    with pytest.raises(KeyboardInterrupt):
        reconciler.drain_pending(operation_id="op-1")

    assert lifecycle.pending_tokens == [token]


@pytest.mark.parametrize("bad_certificate", [None, object()])
def test_result_rejects_invalid_certificate_type(bad_certificate) -> None:
    with pytest.raises(TypeError, match="certificate"):
        ProjectionReconciliation(_token(_definition("alpha")), bad_certificate)


def test_empty_exception_does_not_stop_recovery() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    bad = _token(definition, work_key="bad")
    good = _token(definition, work_key="good")
    lifecycle.pending_tokens = [bad, good]

    def materialize(_tx, token):
        if token == bad:
            raise RuntimeError()
        return "hash-good"

    dispatcher = ProjectionReconciler(
        lifecycle, registry=ProjectionRegistry([definition]), materializers={"alpha": materialize}
    )
    batch = dispatcher.drain_pending(operation_id="retry")
    assert [item.token for item in batch.reconciled] == [good]
    assert batch.failures[0].token == bad
    assert batch.failures[0].error == "RuntimeError: "
    assert lifecycle.pending_tokens == [bad]


def test_falsey_callable_derivation_factory_is_used() -> None:
    class Factory:
        def __bool__(self):
            return False

        def __call__(self, operation_id, token):
            return "custom-receipt"

    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    token = _token(definition)
    lifecycle.pending_tokens = [token]
    dispatcher = ProjectionReconciler(
        lifecycle, registry=ProjectionRegistry([definition]),
        materializers={"alpha": _noop_materializer}, derivation_id_factory=Factory(),
    )
    result = dispatcher.commit_tokens([token], operation_id="op")
    assert result[0].certificate.derivation_id == "custom-receipt"


@pytest.mark.parametrize("limit", [True, False, 0, -1, 1.5, None])
def test_invalid_recovery_limits_do_not_read(limit) -> None:
    lifecycle = _FakeLifecycle()
    dispatcher = ProjectionReconciler(lifecycle, registry=ProjectionRegistry(), materializers={})
    with pytest.raises(ValueError, match="limit"):
        dispatcher.drain_pending(operation_id="op", limit=limit)
    assert lifecycle.pending_calls == []


def test_unknown_and_wrong_version_recovery_still_reaches_valid_work() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    unknown = _token(_definition("unknown"), work_key="unknown")
    wrong = _token(definition, work_key="wrong", definition_version=2)
    good = _token(definition, work_key="good")
    lifecycle.pending_tokens = [unknown, wrong, good]
    dispatcher = ProjectionReconciler(
        lifecycle, registry=ProjectionRegistry([definition]), materializers={"alpha": _noop_materializer}
    )
    batch = dispatcher.drain_pending(operation_id="op")
    assert [item.token for item in batch.reconciled] == [good]
    assert [item.token for item in batch.failures] == [unknown, wrong]
    assert lifecycle.pending_tokens == [unknown, wrong]


def test_batch_validation_precedes_any_commit() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    valid = _token(definition)
    lifecycle.pending_tokens = [valid]
    dispatcher = ProjectionReconciler(
        lifecycle, registry=ProjectionRegistry([definition]), materializers={"alpha": _noop_materializer}
    )
    with pytest.raises(ValueError, match="unknown"):
        dispatcher.commit_tokens([valid, _token(_definition("unknown"))], operation_id="op")
    assert lifecycle.commit_calls == []
    assert lifecycle.pending_tokens == [valid]


def test_unscoped_drain_keeps_global_pending_call_and_diagnostics() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    foreign = _definition("beta.projection")
    good = _token(definition, work_key="good")
    unsupported = _token(foreign, work_key="foreign")
    lifecycle.pending_tokens = [good, unsupported]
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition, foreign]),
        materializers={"alpha": _noop_materializer},
    )

    batch = dispatcher.drain_pending(operation_id="op", limit=5)

    assert lifecycle.pending_calls == [5]
    assert lifecycle.pending_scopes == [None]
    assert [item.token for item in batch.reconciled] == [good]
    assert [item.token for item in batch.failures] == [unsupported]


def test_scoped_drain_forwards_scope_and_recovers_behind_foreign_work() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    foreign = _definition("beta.projection")
    foreign_tokens = [_token(foreign, work_key=f"foreign-{index}") for index in range(5)]
    good = _token(definition, work_key="good")
    lifecycle.pending_tokens = [*foreign_tokens, good]
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition, foreign]),
        materializers={"alpha": _noop_materializer, "beta.projection": _noop_materializer},
    )

    batch = dispatcher.drain_pending(operation_id="op", limit=1, definition_id="alpha")

    assert lifecycle.pending_scopes == ["alpha"]
    assert [item.token for item in batch.reconciled] == [good]
    assert batch.failures == ()
    assert lifecycle.pending_tokens == foreign_tokens


@pytest.mark.parametrize("bad_scope", ["", "   ", 3, True, -1])
def test_invalid_scopes_are_rejected_before_pending_read(bad_scope) -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition]),
        materializers={"alpha": _noop_materializer},
    )

    with pytest.raises((ValueError, TypeError)):
        dispatcher.drain_pending(operation_id="op", definition_id=bad_scope)  # type: ignore[arg-type]

    assert lifecycle.pending_calls == []
    assert lifecycle.pending_scopes == []


def test_unknown_and_materializerless_scopes_rejected_before_pending_read() -> None:
    lifecycle = _FakeLifecycle()
    definition = _definition("alpha")
    other = _definition("beta.projection")
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition, other]),
        materializers={"alpha": _noop_materializer},
    )

    with pytest.raises(ValueError, match="unknown projection definition"):
        dispatcher.drain_pending(operation_id="op", definition_id="ghost.projection")
    with pytest.raises(ValueError, match="no materializer"):
        dispatcher.drain_pending(operation_id="op", definition_id="beta.projection")

    assert lifecycle.pending_calls == []
    assert lifecycle.pending_scopes == []


def test_scoped_drain_rejects_wrong_definition_result_before_materializing() -> None:
    definition = _definition("alpha")
    foreign = _definition("beta.projection")
    foreign_token = _token(foreign, work_key="foreign")

    class _LeakyScopedLifecycle(_FakeLifecycle):
        def pending(self, *, limit: int = 100, definition_id: str | None = None):
            self.pending_calls.append(limit)
            self.pending_scopes.append(definition_id)
            return (foreign_token,)

    lifecycle = _LeakyScopedLifecycle()
    materializer = _RecordingMaterializer("alpha")
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition, foreign]),
        materializers={"alpha": materializer, "beta.projection": _noop_materializer},
    )

    with pytest.raises(Exception, match="different definition"):
        dispatcher.drain_pending(operation_id="op", definition_id="alpha")

    assert materializer.tokens == []
    assert lifecycle.commit_calls == []


class _LegacyPendingLifecycle(_FakeLifecycle):
    def pending(self, *, limit: int = 100):  # type: ignore[override]
        self.pending_calls.append(limit)
        return tuple(self.pending_tokens[:limit])


def test_legacy_pending_adapter_without_keyword_fails_loudly_without_global_fallback() -> None:
    lifecycle = _LegacyPendingLifecycle()
    definition = _definition("alpha")
    lifecycle.pending_tokens = [_token(definition)]
    dispatcher = ProjectionReconciler(
        lifecycle,
        registry=ProjectionRegistry([definition]),
        materializers={"alpha": _noop_materializer},
    )

    with pytest.raises(TypeError):
        dispatcher.drain_pending(operation_id="op", definition_id="alpha")

    assert lifecycle.commit_calls == []
    assert lifecycle.pending_tokens == [_token(definition)]
