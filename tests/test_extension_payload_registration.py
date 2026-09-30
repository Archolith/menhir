"""Tests for payload schema registration through the extension surface.

Covers: PayloadSchema construction validation, PayloadSchemaRegistry immutability and
duplicate refusal, validator trust boundary (must return None, cannot mutate or replace
the payload), ExtensionRegistration payload_schemas typing guard and backwards
compatibility, per-extension registry resolution keyed by extension_id (kind collisions
across extensions allowed), invalid registries failing in resolve_extensions before any
side effect, and the public reexport of PayloadSchema/PayloadSchemaRegistry via
``menhir.extensions``.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Mapping

import pytest

from menhir.domain.document_payload import PayloadSchema, PayloadSchemaRegistry
from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.extensions import (
    CORE_API_VERSION,
    ExtensionRegistration,
    ResolvedExtensions,
    ViewKind,
    resolve_extensions,
)
from menhir.extensions import PayloadSchema as ExportedPayloadSchema
from menhir.extensions import PayloadSchemaRegistry as ExportedPayloadSchemaRegistry


class _StubKind(ViewKind):
    """Minimal concrete ViewKind for registration tests."""

    name = "payload_widget"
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


def _accept_nothing(payload: Mapping[str, Any]) -> None:
    if "required" not in payload:
        raise ValueError("payload must contain 'required'")


def _schema(
    kind: str = "widget",
    version: str = "1.0.0",
    validate: Any = None,
) -> PayloadSchema:
    return PayloadSchema(
        kind=kind,
        version=version,
        validate=_accept_nothing if validate is None else validate,
    )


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
        fold=lambda target, assertions, as_of: None,
    )


def _registration(
    extension_id: str = "ext.one",
    payload_schemas: tuple[PayloadSchema, ...] = (),
    view_kind: ViewKind | None = None,
) -> ExtensionRegistration:
    return ExtensionRegistration(
        extension_id=extension_id,
        projection=_definition(definition_id=extension_id+".projection"),
        view_kind=view_kind,
        core_api_version=CORE_API_VERSION,
        payload_schemas=payload_schemas,
    )


# ---------------------------------------------------------------------------
# PayloadSchema construction
# ---------------------------------------------------------------------------


class TestPayloadSchema:
    @pytest.mark.unit
    def test_valid_schema_accepted(self) -> None:
        schema = _schema()
        assert schema.kind == "widget"
        assert schema.version == "1.0.0"

    @pytest.mark.unit
    def test_blank_kind_refused(self) -> None:
        with pytest.raises(ValueError, match="kind"):
            _schema(kind="  ")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "version",
        [
            "",
            "1",
            "1.0",
            "1.0.0.0",
            "01.0.0",
            "1.00.0",
            "1.0.00",
            "v1.0.0",
            "1.0.0-alpha",
            "1.0.0+build",
            "1.0.x",
            "-1.0.0",
        ],
    )
    def test_non_strict_semver_refused(self, version: str) -> None:
        with pytest.raises(ValueError, match="semver"):
            _schema(version=version)

    @pytest.mark.unit
    def test_zero_versions_accepted(self) -> None:
        assert _schema(version="0.0.0").version == "0.0.0"

    @pytest.mark.unit
    def test_non_callable_validate_refused(self) -> None:
        with pytest.raises(TypeError, match="callable"):
            _schema(validate="not callable")

    @pytest.mark.unit
    def test_schema_is_frozen(self) -> None:
        schema = _schema()
        with pytest.raises(Exception):
            schema.kind = "other"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# PayloadSchemaRegistry
# ---------------------------------------------------------------------------


class TestPayloadSchemaRegistry:
    @pytest.mark.unit
    def test_snapshot_preserves_declaration_order(self) -> None:
        first = _schema(kind="a")
        second = _schema(kind="b", version="2.0.0")
        registry = PayloadSchemaRegistry((first, second))
        assert registry.schemas == (first, second)
        assert registry.schemas[0] is first

    @pytest.mark.unit
    def test_duplicate_refused_even_if_identical(self) -> None:
        with pytest.raises(ValueError, match="duplicate payload schema"):
            PayloadSchemaRegistry((_schema(), _schema()))

    @pytest.mark.unit
    def test_same_kind_different_versions_accepted(self) -> None:
        registry = PayloadSchemaRegistry((_schema(version="1.0.0"), _schema(version="2.0.0")))
        assert registry.get("widget", "1.0.0") is not None
        assert registry.get("widget", "2.0.0") is not None

    @pytest.mark.unit
    def test_unknown_entry_type_refused(self) -> None:
        with pytest.raises(TypeError):
            PayloadSchemaRegistry(("not-a-schema",))

    @pytest.mark.unit
    def test_get_unknown_returns_none(self) -> None:
        assert PayloadSchemaRegistry(()).get("widget", "1.0.0") is None

    @pytest.mark.unit
    def test_validate_returns_frozen_mapping(self) -> None:
        registry = PayloadSchemaRegistry((_schema(),))
        source = {"required": True, "nested": {"inner": [1, 2]}}
        frozen = registry.validate("widget", "1.0.0", source)
        assert isinstance(frozen, MappingProxyType)
        assert isinstance(frozen["nested"], MappingProxyType)
        assert frozen["nested"]["inner"] == (1, 2)

    @pytest.mark.unit
    def test_validate_unknown_kind_or_version_refused(self) -> None:
        registry = PayloadSchemaRegistry((_schema(),))
        with pytest.raises(ValueError, match="no payload schema registered"):
            registry.validate("other", "1.0.0", {})
        with pytest.raises(ValueError, match="no payload schema registered"):
            registry.validate("widget", "9.9.9", {})

    @pytest.mark.unit
    def test_validator_receives_frozen_payload_cannot_mutate(self) -> None:
        seen: list[Mapping[str, Any]] = []

        def spy(payload: Mapping[str, Any]) -> None:
            seen.append(payload)
            with pytest.raises(TypeError):
                payload["injected"] = True  # type: ignore[index]
            with pytest.raises(TypeError):
                payload["nested"]["injected"] = True  # type: ignore[index]

        registry = PayloadSchemaRegistry((_schema(validate=spy),))
        registry.validate("widget", "1.0.0", {"nested": {"x": 1}})
        assert seen and "injected" not in seen[0]

    @pytest.mark.unit
    def test_validator_cannot_replace_payload(self) -> None:
        def transformer(payload: Mapping[str, Any]) -> Mapping[str, Any]:
            return {"replaced": True}

        registry = PayloadSchemaRegistry((_schema(validate=transformer),))
        with pytest.raises(ValueError, match="must return None"):
            registry.validate("widget", "1.0.0", {"required": True})


# ---------------------------------------------------------------------------
# ExtensionRegistration payload_schemas guard and backwards compatibility
# ---------------------------------------------------------------------------


class TestExtensionRegistrationPayloadSchemas:
    @pytest.mark.unit
    def test_default_is_empty_tuple(self) -> None:
        registration = ExtensionRegistration(
            extension_id="ext.legacy",
            projection=_definition(),
        )
        assert registration.payload_schemas == ()

    @pytest.mark.unit
    def test_non_tuple_refused(self) -> None:
        with pytest.raises(TypeError, match="payload_schemas"):
            ExtensionRegistration(
                extension_id="ext.one",
                projection=_definition(),
                payload_schemas=[_schema()],  # type: ignore[arg-type]
            )

    @pytest.mark.unit
    def test_non_schema_members_refused(self) -> None:
        with pytest.raises(TypeError, match="payload_schemas"):
            ExtensionRegistration(
                extension_id="ext.one",
                projection=_definition(),
                payload_schemas=("not-a-schema",),  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# resolve_extensions payload registry wiring
# ---------------------------------------------------------------------------


class TestResolveExtensionsPayloadRegistries:
    @pytest.mark.unit
    def test_empty_batch_yields_empty_mapping(self) -> None:
        resolved = resolve_extensions(())
        assert resolved.payload_schemas == {}

    @pytest.mark.unit
    def test_registries_keyed_by_extension_id(self) -> None:
        first = _registration(extension_id="ext.a", payload_schemas=(_schema(kind="a"),))
        second = _registration(
            extension_id="ext.b",
            payload_schemas=(_schema(kind="a"), _schema(kind="b", version="2.0.0")),
        )
        resolved = resolve_extensions([first, second])
        assert set(resolved.payload_schemas) == {"ext.a", "ext.b"}
        assert resolved.payload_schemas["ext.a"].get("a", "1.0.0") is not None
        assert resolved.payload_schemas["ext.b"].get("a", "1.0.0") is not None
        assert resolved.payload_schemas["ext.b"].get("b", "2.0.0") is not None

    @pytest.mark.unit
    def test_same_kind_across_extensions_isolated(self) -> None:
        first = _registration(
            extension_id="ext.a", payload_schemas=(_schema(kind="shared", version="1.0.0"),)
        )
        second = _registration(
            extension_id="ext.b", payload_schemas=(_schema(kind="shared", version="1.0.0"),)
        )
        resolved = resolve_extensions([first, second])
        frozen_a = resolved.payload_schemas["ext.a"].validate("shared", "1.0.0", {"required": 1})
        frozen_b = resolved.payload_schemas["ext.b"].validate("shared", "1.0.0", {"required": 2})
        assert frozen_a["required"] == 1
        assert frozen_b["required"] == 2

    @pytest.mark.unit
    def test_registration_without_schemas_gets_empty_registry(self) -> None:
        resolved = resolve_extensions([_registration(extension_id="ext.plain")])
        assert isinstance(resolved.payload_schemas["ext.plain"], PayloadSchemaRegistry)
        assert resolved.payload_schemas["ext.plain"].schemas == ()

    @pytest.mark.unit
    def test_duplicate_schema_batch_fails_in_resolve_before_runtime(self) -> None:
        registration = _registration(
            extension_id="ext.bad",
            payload_schemas=(_schema(), _schema()),
        )
        with pytest.raises(ValueError, match="duplicate payload schema"):
            resolve_extensions([registration])

    @pytest.mark.unit
    def test_invalid_schema_fails_before_resolution(self) -> None:
        with pytest.raises(ValueError, match="semver"):
            _registration(extension_id="ext.bad", payload_schemas=(_schema(version="1.0.0-alpha"),))

    @pytest.mark.unit
    def test_payload_mapping_is_immutable(self) -> None:
        resolved = resolve_extensions(())
        with pytest.raises(TypeError):
            resolved.payload_schemas["ext.sneaky"] = PayloadSchemaRegistry(())  # type: ignore[index]

    @pytest.mark.unit
    def test_old_registration_still_resolves_and_defaults_preserved(self) -> None:
        registration = ExtensionRegistration(
            extension_id="ext.old",
            projection=_definition(definition_id="ext.old.projection"),
            view_kind=_StubKind(),
            core_api_version=CORE_API_VERSION,
        )
        resolved = resolve_extensions([registration])
        assert resolved.registrations == (registration,)
        assert resolved.payload_schemas == {"ext.old": PayloadSchemaRegistry(())}


# ---------------------------------------------------------------------------
# Backwards compatibility of ResolvedExtensions
# ---------------------------------------------------------------------------


class TestResolvedExtensionsBackwardsCompatibility:
    @pytest.mark.unit
    def test_manual_construction_defaults_to_empty_mapping(self) -> None:
        resolved = ResolvedExtensions(
            view_kinds=MappingProxyType({}),
            projection_registry=None,  # type: ignore[arg-type]
            registrations=(),
        )
        assert isinstance(resolved.payload_schemas, MappingProxyType)
        assert dict(resolved.payload_schemas) == {}

    @pytest.mark.unit
    def test_public_reexports(self) -> None:
        assert ExportedPayloadSchema is PayloadSchema
        assert ExportedPayloadSchemaRegistry is PayloadSchemaRegistry


def test_manual_payload_registry_mapping_defensively_copied():
    registry = PayloadSchemaRegistry((_schema(),))
    source = {"example": registry}
    resolved = ResolvedExtensions(MappingProxyType({}), None, (), source)
    source.clear()
    assert resolved.payload_schemas["example"] is registry
    with pytest.raises(TypeError):
        resolved.payload_schemas["new"] = registry


def test_invalid_payload_registration_precedes_runtime_resources(monkeypatch):
    from menhir.core import build_memory_services
    from menhir.config import MemorySettings
    def forbidden(*args, **kwargs):
        pytest.fail("runtime resource constructed before registration rejection")
    monkeypatch.setattr("menhir.core.bootstrap.Neo4jRepository", forbidden)
    registration = _registration(payload_schemas=(_schema(), _schema()))
    with pytest.raises(ValueError, match="duplicate payload schema"):
        build_memory_services(MemorySettings(), extensions=(registration,))
