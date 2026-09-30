"""Public extension surface for host applications.

This module is the stable import point for the registration-only subset of the planned
extension source API. It reexports the EXISTING projection contract and ``ViewKind``
vocabulary without copying domain models or introducing repositories into the public
exports.

Design decision (constructor-time validation): extension registrations are resolved and
validated entirely BEFORE any runtime resource is created, because a partially registered
running runtime is not a state this slice supports. There is deliberately no post-start
bootstrap hook, no discovery, no dynamic import hooks, and no global mutation: the host
application explicitly passes ``extensions`` to ``build_memory_services``.

This is the registration-only subset. Payload schemas are registered declaratively here
and resolved into per-extension ``PayloadSchemaRegistry`` snapshots before any runtime
resource is created. Grant and source support in the full source API is intentionally NOT
faked here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from collections.abc import Iterable, Mapping

from menhir.domain.document_payload import PayloadSchema, PayloadSchemaRegistry
from menhir.domain.projection import (
    ProjectionAbstention,
    ProjectionDefinition,
    ProjectionMaterialization,
    ProjectionOutcome,
    ProjectionRegistry,
    ProjectionRetirement,
    ProjectionTarget,
    evaluate_projection,
)
from menhir.infrastructure.view_models import ViewKind
from menhir.infrastructure.view_repository import ViewRepository as _ViewRepository
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

__all__ = [
    "CORE_API_VERSION",
    "EMPTY_EXTENSIONS",
    "ExtensionRegistration",
    "PayloadSchema",
    "PayloadSchemaRegistry",
    "ProjectionAbstention",
    "ProjectionDefinition",
    "ProjectionMaterialization",
    "ProjectionOutcome",
    "ProjectionRegistry",
    "ProjectionRetirement",
    "ProjectionTarget",
    "ResolvedExtensions",
    "ViewKind",
    "evaluate_projection",
    "resolve_extensions",
]

#: Version of the core registration contract this slice speaks. A registration whose
#: declared ``core_api_version`` differs is rejected at resolution time.
CORE_API_VERSION = "0.1.0"

#: Built-in ViewKind vocabulary (merged into every resolved registry, preserved as-is).
BUILTIN_VIEW_KINDS: Mapping[str, ViewKind] = MappingProxyType(dict(_ViewRepository.KINDS))


@dataclass(frozen=True)
class ExtensionRegistration:
    """One extension's registration-only contribution to a memory runtime.

    This is an explicitly registration-only subset of the planned full source API: it
    carries a projection definition, optionally one new ViewKind, and an optional tuple
    of payload schemas (each a named, versioned validator). Grant and source support
    remain deliberately absent until that tranche exists.
    """

    extension_id: str
    projection: ProjectionDefinition
    view_kind: ViewKind | None = None
    core_api_version: str = CORE_API_VERSION
    payload_schemas: tuple[PayloadSchema, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.extension_id, str) or not self.extension_id.strip():
            raise ValueError("ExtensionRegistration.extension_id must be a non-blank string")
        if not isinstance(self.projection, ProjectionDefinition):
            raise TypeError("ExtensionRegistration.projection must be a ProjectionDefinition")
        if self.view_kind is not None and not isinstance(self.view_kind, ViewKind):
            raise TypeError("ExtensionRegistration.view_kind must be a ViewKind or None")
        if not isinstance(self.core_api_version, str) or not self.core_api_version.strip():
            raise ValueError("ExtensionRegistration.core_api_version must be a non-blank string")
        if type(self.payload_schemas) is not tuple or any(
            not isinstance(schema, PayloadSchema) for schema in self.payload_schemas
        ):
            raise TypeError(
                "ExtensionRegistration.payload_schemas must be a tuple of PayloadSchema values"
            )


@dataclass(frozen=True)
class ResolvedExtensions:
    """Immutable result of validating one registration batch.

    ``view_kinds`` is the full additive map (builtins preserved plus extension kinds) that
    the adapter passes to its ViewRepository; ``projection_registry`` is the immutable
    registry (built-in scalar projection preserved plus extension definitions);
    ``registrations`` is the snapshotted, validated batch in declaration order.
    ``payload_schemas`` maps each registered ``extension_id`` to its immutable
    ``PayloadSchemaRegistry`` snapshot (empty mapping for registrations without schemas;
    schema kinds may coincide across distinct extensions without collision).

    The ViewKind objects themselves are trusted and not promised deeply immutable; the
    mappings and registries here are.
    """

    view_kinds: Mapping[str, ViewKind]
    projection_registry: ProjectionRegistry
    registrations: tuple[ExtensionRegistration, ...]
    payload_schemas: Mapping[str, PayloadSchemaRegistry] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if not isinstance(self.payload_schemas, Mapping):
            raise TypeError("payload_schemas must be a mapping")
        snapshot = dict(self.payload_schemas)
        if any(not isinstance(key, str) or not key.strip() or
               not isinstance(value, PayloadSchemaRegistry) for key, value in snapshot.items()):
            raise TypeError("payload_schemas requires extension ids and PayloadSchemaRegistry values")
        object.__setattr__(self, "payload_schemas", MappingProxyType(snapshot))


def resolve_extensions(
    extensions: Iterable[ExtensionRegistration] | None,
) -> ResolvedExtensions:
    """Validate an entire registration batch BEFORE any resource is created.

    Pure: no global mutation, no discovery, no side effects. Rejects blank extension ids,
    wrong types, duplicate extension ids, duplicate definition ids (even identical ones,
    including collisions with the built-in scalar projection), ViewKind names that collide
    with builtins or each other, projections whose ``output_view_kind`` names no registered
    kind, registrations declaring an incompatible ``core_api_version``, and invalid
    payload schema batches. Every per-extension ``PayloadSchemaRegistry`` is built for the
    entire batch BEFORE any side effect, keyed by ``extension_id``; schema kinds may
    coincide across distinct extensions without collision. An extension may reference a
    built-in kind by leaving ``view_kind`` as None.
    """
    registrations = () if extensions is None else tuple(extensions)
    payload_registries: dict[str, PayloadSchemaRegistry] = {}
    for registration in registrations:
        if not isinstance(registration, ExtensionRegistration):
            raise TypeError("extensions must contain ExtensionRegistration values")
        payload_registries[registration.extension_id] = PayloadSchemaRegistry(
            registration.payload_schemas
        )
    seen_extension_ids: set[str] = set()
    seen_definition_ids: set[str] = {SCALAR_STATE_PROJECTION.definition_id}
    kinds: dict[str, ViewKind] = dict(BUILTIN_VIEW_KINDS)
    definitions = [SCALAR_STATE_PROJECTION]
    for registration in registrations:
        if registration.extension_id in seen_extension_ids:
            raise ValueError(
                f"duplicate extension_id {registration.extension_id!r} in registration batch"
            )
        seen_extension_ids.add(registration.extension_id)
        if registration.core_api_version != CORE_API_VERSION:
            raise ValueError(
                f"extension {registration.extension_id!r} declares core_api_version "
                f"{registration.core_api_version!r}; this core speaks {CORE_API_VERSION!r}"
            )
        projection = registration.projection
        if projection.definition_id in seen_definition_ids:
            raise ValueError(
                f"extension {registration.extension_id!r} registers duplicate projection "
                f"definition_id {projection.definition_id!r}"
            )
        if registration.view_kind is not None:
            kind_name = getattr(registration.view_kind, "name", None)
            if not isinstance(kind_name, str) or not kind_name.strip():
                raise ValueError("ViewKind.name must be a non-blank string")
            if kind_name in kinds:
                raise ValueError(
                    f"extension {registration.extension_id!r} registers ViewKind name "
                    f"{kind_name!r}, which is already registered (builtin or duplicate)"
                )
            kinds[kind_name] = registration.view_kind
        seen_definition_ids.add(projection.definition_id)
        definitions.append(projection)
    # Resolve cross-extension references after gathering the whole batch, so
    # declaration order cannot change acceptance of an otherwise valid registry.
    for registration in registrations:
        if registration.projection.output_view_kind not in kinds:
            raise ValueError(
                f"extension {registration.extension_id!r} projects output_view_kind "
                f"{registration.projection.output_view_kind!r}, which is not a registered ViewKind"
            )
    return ResolvedExtensions(
        view_kinds=MappingProxyType(dict(kinds)),
        projection_registry=ProjectionRegistry(definitions),
        registrations=registrations,
        payload_schemas=MappingProxyType(dict(payload_registries)),
    )


#: Backwards-compatible default for manual ``BuildArtifacts`` construction: an empty batch
#: resolved against the built-in vocabulary.
EMPTY_EXTENSIONS: ResolvedExtensions = resolve_extensions(())
