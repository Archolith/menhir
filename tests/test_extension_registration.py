"""Tests for the bounded extension registration slice.

Covers: batch validation before constructor side effects, instance/default isolation,
additive preservation of built-in ViewKinds and the scalar projection, the real
builder -> adapter -> ViewRepository path (external clients mocked), and public
import/evaluation use of ``menhir.extensions``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

import pytest

from menhir.config import MemorySettings
from menhir.core import BuildArtifacts, build_memory_services
from menhir.domain.projection import (
    ProjectionDefinition,
    ProjectionMaterialization,
    ProjectionOutcome,
    ProjectionRegistry,
    ProjectionTarget,
)
from menhir.extensions import (
    CORE_API_VERSION,
    EMPTY_EXTENSIONS,
    ExtensionRegistration,
    ResolvedExtensions,
    ViewKind,
    evaluate_projection,
    resolve_extensions,
)
from menhir.infrastructure.view_models import CounterKind, ScalarStateKind
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION


class _StubKind(ViewKind):
    """Minimal concrete ViewKind for registration tests."""

    name = "extension_widget"
    read_fields = "n.uuid AS uuid, n.view_value AS value"

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"view_value": str(payload.get("widget", ""))}

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"uuid": row.get("uuid"), "value": row.get("value")}

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return str(payload.get("widget", ""))

    def signature(self, payload: dict[str, Any]) -> str:
        return f"widget:{payload.get('widget', '')}"

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        return (f"Widget {subject}", f"widget {subject} = {payload.get('widget', '')}")


def _definition(
    definition_id: str = "ext.projection",
    output_view_kind: str = "scalar_state",
) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id=definition_id,
        version=1,
        input_assertion_types=frozenset({"ext.assertion"}),
        output_view_kind=output_view_kind,
        assertion_id_resolver=lambda assertion: str(assertion["id"]),
        assertion_type_resolver=lambda assertion: str(assertion["type"]),
        target_resolver=lambda assertion: ProjectionTarget(
            subject_id=str(assertion["subject"])
        ),
        fold=lambda target, assertions, as_of: _fold_widget(target, assertions),
    )


def _fold_widget(target: ProjectionTarget, assertions: tuple[object, ...]) -> ProjectionOutcome:
    return ProjectionMaterialization(
        target=target,
        view_kind="scalar_state",
        payload={"count": len(assertions)},
        contributor_ids=tuple(str(assertion["id"]) for assertion in assertions),
    )


def _registration(
    extension_id: str = "ext.one",
    definition_id: str = "ext.projection",
    output_view_kind: str = "scalar_state",
    view_kind: ViewKind | None = None,
    core_api_version: str = CORE_API_VERSION,
) -> ExtensionRegistration:
    return ExtensionRegistration(
        extension_id=extension_id,
        projection=_definition(definition_id, output_view_kind),
        view_kind=view_kind,
        core_api_version=core_api_version,
    )


# ---------------------------------------------------------------------------
# Pure batch validation
# ---------------------------------------------------------------------------


class TestResolveExtensionsValidation:
    @pytest.mark.unit
    def test_empty_batch_preserves_builtins(self) -> None:
        resolved = resolve_extensions(())
        assert isinstance(resolved, ResolvedExtensions)
        assert resolved.registrations == ()
        assert set(resolved.view_kinds) >= {"scalar_state", "scalar_history"}
        assert resolved.view_kinds["scalar_state"].name == "scalar_state"
        assert SCALAR_STATE_PROJECTION in resolved.projection_registry.definitions

    @pytest.mark.unit
    def test_builtin_view_kind_objects_preserved(self) -> None:
        resolved = resolve_extensions(())
        assert resolved.view_kinds["counter"].__class__ is CounterKind
        assert resolved.view_kinds["scalar_state"].__class__ is ScalarStateKind

    @pytest.mark.unit
    def test_blank_extension_id_rejected(self) -> None:
        with pytest.raises(ValueError, match="extension_id"):
            resolve_extensions([_registration(extension_id="  ")])

    @pytest.mark.unit
    def test_wrong_type_rejected(self) -> None:
        with pytest.raises(TypeError):
            resolve_extensions(["not-a-registration"])

    @pytest.mark.unit
    def test_duplicate_extension_id_rejected(self) -> None:
        batch = [_registration(), _registration(extension_id="ext.one", definition_id="ext.two")]
        with pytest.raises(ValueError, match="duplicate extension_id"):
            resolve_extensions(batch)

    @pytest.mark.unit
    def test_duplicate_definition_id_rejected_even_if_identical(self) -> None:
        first = _registration(extension_id="ext.a", definition_id="ext.same")
        second = _registration(extension_id="ext.b", definition_id="ext.same")
        with pytest.raises(ValueError, match="duplicate projection definition_id"):
            resolve_extensions([first, second])

    @pytest.mark.unit
    def test_definition_id_colliding_with_builtin_scalar_rejected(self) -> None:
        registration = _registration(
            extension_id="ext.scalar-clone",
            definition_id=SCALAR_STATE_PROJECTION.definition_id,
        )
        with pytest.raises(ValueError, match="duplicate projection definition_id"):
            resolve_extensions([registration])

    @pytest.mark.unit
    def test_duplicate_view_kind_name_rejected(self) -> None:
        kind = _StubKind()
        batch = [
            _registration(extension_id="ext.a", view_kind=kind),
            _registration(extension_id="ext.b", definition_id="ext.second", view_kind=_StubKind()),
        ]
        with pytest.raises(ValueError, match="already registered"):
            resolve_extensions(batch)

    @pytest.mark.unit
    def test_builtin_view_kind_name_collision_rejected(self) -> None:
        class _CounterClone(CounterKind):
            pass

        registration = _registration(
            extension_id="ext.clash", view_kind=_CounterClone()
        )
        with pytest.raises(ValueError, match="already registered"):
            resolve_extensions([registration])

    @pytest.mark.unit
    def test_unknown_output_view_kind_rejected(self) -> None:
        registration = _registration(output_view_kind="no_such_kind")
        with pytest.raises(ValueError, match="output_view_kind"):
            resolve_extensions([registration])

    @pytest.mark.unit
    def test_incompatible_core_api_version_rejected(self) -> None:
        registration = _registration(core_api_version="9.9.9")
        with pytest.raises(ValueError, match="core_api_version"):
            resolve_extensions([registration])

    @pytest.mark.unit
    def test_extension_may_reference_builtin_kind_with_none(self) -> None:
        resolved = resolve_extensions([_registration(view_kind=None)])
        assert "extension_widget" not in resolved.view_kinds
        assert "ext.projection" in resolved.projection_registry

    @pytest.mark.unit
    def test_valid_batch_is_fully_additive(self) -> None:
        registration = _registration(view_kind=_StubKind())
        resolved = resolve_extensions([registration])
        assert set(resolved.view_kinds) >= {
            "counter",
            "timeline",
            "scalar_state",
            "scalar_history",
            "extension_widget",
        }
        assert resolved.projection_registry.get("typed_scalar.current_state")
        assert resolved.projection_registry.get("ext.projection")
        assert resolved.registrations == (registration,)

    @pytest.mark.unit
    def test_inputs_not_mutated(self) -> None:
        batch = [_registration(view_kind=_StubKind())]
        before = set(EMPTY_EXTENSIONS.view_kinds)
        resolve_extensions(batch)
        assert set(EMPTY_EXTENSIONS.view_kinds) == before

    @pytest.mark.unit
    def test_registry_is_immutable_mapping(self) -> None:
        resolved = resolve_extensions(())
        with pytest.raises(TypeError):
            resolved.view_kinds["sneaky"] = _StubKind()  # type: ignore[index]


# ---------------------------------------------------------------------------
# Public import and evaluation use
# ---------------------------------------------------------------------------


class TestPublicEvaluationUse:
    @pytest.mark.unit
    def test_public_evaluate_projection_runs_extension_fold(self) -> None:
        definition = _definition()
        registry = ProjectionRegistry(
            (SCALAR_STATE_PROJECTION, definition)
        )
        assert isinstance(registry, ProjectionRegistry)
        matching = registry.definitions_for_assertion_type("ext.assertion")
        assert matching == (definition,)
        outcomes = evaluate_projection(
            definition,
            [
                {"id": "a1", "type": "ext.assertion", "subject": "s1"},
                {"id": "a2", "type": "ext.assertion", "subject": "s1"},
                {"id": "u1", "type": "typed_scalar.absolute", "subject": "ignored"},
            ],
            as_of=datetime.now(timezone.utc),
        )
        assert len(outcomes) == 1
        outcome = outcomes[0]
        assert isinstance(outcome, ProjectionMaterialization)
        assert outcome.view_kind == "scalar_state"
        assert outcome.contributor_ids == ("a1", "a2")


# ---------------------------------------------------------------------------
# Builder -> adapter -> ViewRepository path (external clients mocked)
# ---------------------------------------------------------------------------


def _build_with_stub_clients(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> BuildArtifacts:
    """Run the real builder with only external collaborators stubbed."""
    import menhir.core.bootstrap as bootstrap_mod

    monkeypatch.setattr(
        bootstrap_mod, "Neo4jRepository", lambda **kwargs: object()
    )

    class _StubGraphitiClient:
        available = True

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.llm_client_ref = None
            self.embedder_ref = None
            self.reranker_ref = None

    class _StubLLMAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.base_url = ""
            self.api_key = ""
            self.chat_model = ""
            self.embed_model = ""
            self.backend = None

        def chat_model_name(self) -> str:
            return ""

        def embed_model_name(self) -> str:
            return ""

    monkeypatch.setattr(
        bootstrap_mod,
        "GraphitiClient",
        type("GraphitiClient", (), {
            "from_settings_with_capabilities": staticmethod(
                lambda settings, llm_enabled=True, reranker_enabled=True: _StubGraphitiClient()
            ),
        }),
    )
    monkeypatch.setattr(
        bootstrap_mod,
        "LLMAdapter",
        type("LLMAdapter", (), {
            "from_settings": staticmethod(lambda settings: _StubLLMAdapter()),
        }),
    )
    return build_memory_services(settings=MemorySettings(), **kwargs)


class TestBuilderToViewRepositoryPath:
    @pytest.mark.unit
    def test_build_passes_additive_full_map_to_view_repository(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = _build_with_stub_clients(
            monkeypatch,
            extensions=[_registration(view_kind=_StubKind())],
        )
        kinds: Mapping[str, ViewKind] = built.graph_adapter._views.KINDS
        # Builtins preserved additively, extension kind present.
        assert "scalar_state" in kinds
        assert "counter" in kinds
        assert "extension_widget" in kinds
        assert "ext.projection" in built.extensions.projection_registry
        assert isinstance(built.extensions, ResolvedExtensions)

    @pytest.mark.unit
    def test_build_without_extensions_keeps_default_behavior(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = _build_with_stub_clients(monkeypatch)
        kinds = built.graph_adapter._views.KINDS
        assert "scalar_state" in kinds
        assert "extension_widget" not in kinds
        assert built.extensions.registrations == ()
        assert "ext.projection" not in built.extensions.projection_registry

    @pytest.mark.unit
    def test_validation_fails_before_any_resource_construction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import menhir.core.bootstrap as bootstrap_mod

        def _explode(**kwargs: Any) -> None:
            raise AssertionError("Neo4jRepository must not be constructed for an invalid batch")

        monkeypatch.setattr(bootstrap_mod, "Neo4jRepository", _explode)
        with pytest.raises(ValueError, match="core_api_version"):
            build_memory_services(
                settings=MemorySettings(),
                extensions=[_registration(core_api_version="0.0.1")],
            )


# ---------------------------------------------------------------------------
# Instance / caller isolation
# ---------------------------------------------------------------------------


class TestAdapterInstanceIsolation:
    @pytest.mark.unit
    def test_caller_mapping_mutation_does_not_leak_into_adapter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kind = _StubKind()
        view_kinds = dict(EMPTY_EXTENSIONS.view_kinds)
        view_kinds[kind.name] = kind
        from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

        adapter = MemoryGraphAdapter(neo4j=object(), view_kinds=view_kinds)
        view_kinds["late"] = kind
        assert "late" not in adapter._views.KINDS
        assert "extension_widget" in adapter._views.KINDS
        assert "scalar_state" in adapter._views.KINDS

    @pytest.mark.unit
    def test_default_adapter_matches_builtin_registry(self) -> None:
        from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
        from menhir.infrastructure.view_repository import ViewRepository

        adapter = MemoryGraphAdapter(neo4j=object())
        assert set(adapter._views.KINDS) == set(ViewRepository.KINDS)


@pytest.mark.parametrize("batch", [False, 0, 0.0])
def test_falsey_noniterables_are_not_empty_batches(batch: object) -> None:
    with pytest.raises(TypeError):
        resolve_extensions(batch)


@pytest.mark.parametrize("name", [None, "", "  ", 5])
def test_kind_name_is_validated(name: object) -> None:
    kind = _StubKind()
    kind.name = name
    with pytest.raises(ValueError, match="ViewKind.name"):
        resolve_extensions([_registration(view_kind=kind)])


def test_batch_kind_references_are_order_independent() -> None:
    provider = _registration("provider", "provider.projection", view_kind=_StubKind())
    consumer = _registration("consumer", "consumer.projection", "extension_widget")
    for batch in [(consumer, provider), (provider, consumer)]:
        result = resolve_extensions(batch)
        assert result.projection_registry.get("consumer.projection") is consumer.projection
        assert "extension_widget" in result.view_kinds


def test_invalid_batch_does_not_read_settings_or_construct_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    import menhir.core.bootstrap as bootstrap

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("invalid registration reached startup resources")

    monkeypatch.setattr(bootstrap.MemorySettings, "from_env", forbidden)
    monkeypatch.setattr(bootstrap, "Neo4jRepository", forbidden)
    monkeypatch.setattr(bootstrap.GraphitiClient, "from_settings_with_capabilities", forbidden)
    monkeypatch.setattr(bootstrap.LLMAdapter, "from_settings", forbidden)
    with pytest.raises(ValueError, match="core_api_version"):
        build_memory_services(extensions=[_registration(core_api_version="unsupported")])


def test_default_builder_preserves_legacy_adapter_call_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    import menhir.core.bootstrap as bootstrap
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    calls = []

    def legacy_adapter(*, neo4j: object) -> MemoryGraphAdapter:
        calls.append(neo4j)
        return MemoryGraphAdapter(neo4j=neo4j)

    monkeypatch.setattr(bootstrap, "MemoryGraphAdapter", legacy_adapter)
    built = _build_with_stub_clients(monkeypatch)
    assert calls == [built.neo4j]


def test_builder_registered_kind_reaches_real_record_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    kind = _StubKind()
    built = _build_with_stub_clients(monkeypatch, extensions=[_registration(view_kind=kind)])
    writer = Mock(return_value={"created": True, "uuid": "view-example"})
    monkeypatch.setattr(built.graph_adapter._views, "_write_version", writer)
    result = built.graph_adapter._views.record(kind.name, subject="Example", widget="observed")
    assert result["view_value"] == "observed"
    assert writer.call_args.kwargs["kind"] == kind.name
    assert writer.call_args.kwargs["extra_props"] == {"view_value": "observed"}


def test_registration_input_list_is_snapshotted() -> None:
    batch = [_registration()]
    resolved = resolve_extensions(batch)
    batch.clear()
    assert len(resolved.registrations) == 1
    assert "ext.projection" in resolved.projection_registry
