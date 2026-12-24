"""Experimental registration for trusted extensions passed explicitly by a host."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from inspect import isasyncgenfunction, iscoroutinefunction
from threading import Lock
from types import MappingProxyType
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.domain.projection import ProjectionDefinition, ProjectionRegistry
from menhir.domain.projection_lifecycle import ProjectionWorkToken
from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.publish_fence import CopyFenced, NewText
from menhir.infrastructure.view_repository import (
    ViewKind,
    ViewRepository,
    build_view_repository,
)
from menhir.services.projection_reconciliation import (
    ProjectionWorkerRegistration,
    RetainedWorkPolicy,
)
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

#: Version of the extension contract this Menhir implements: the fields of
#: ``ProjectionExtension``, the materializer call, and the ``ViewRepository`` and
#: ``ProjectionWorkToken`` behaviour a materializer relies on. It is separate from the
#: package version and goes up only when that contract changes incompatibly (#725 D4).
EXTENSION_API_VERSION = 1


@dataclass(frozen=True)
class ProjectionExtension:
    """One definition, its View kind, and a trusted synchronous materializer.

    The author must scope every read and write to the work token's target and
    namespace, and apply any caller access policy before creating that work.
    Namespaces organize memory. Authorization belongs to the host.

    ``extension_api`` is the extension contract version the author built against.
    Registration refuses any value other than ``EXTENSION_API_VERSION``.

    ``semantic_hash`` identifies the definition's semantics at its version. The runtime
    publishes the definition with it at startup; changing it requires a version bump.
    ``on_retained_work`` decides, per pending generation left at an older version after an
    upgrade, ``"migrate"``, ``"retire"``, or ``None`` to leave it pending for an operator
    (#725 D5). The definition's lane asks it in a background job after startup (#1145).
    Without it, all such work stays pending.
    """

    definition: ProjectionDefinition
    view_kind: ViewKind
    materialize: Callable[[ViewRepository, ProjectionWorkToken], str]
    extension_api: int = field(kw_only=True)
    semantic_hash: str = field(kw_only=True)
    on_retained_work: RetainedWorkPolicy | None = field(default=None, kw_only=True)


class ExtensionViewRepository(ViewRepository):
    """The View repository a materializer gets for one work token.

    It reads the erase fence of the token's namespace when it is built, before the materializer
    reads its rows, so ``record`` and the built-in ``record_*`` methods obey an erase (ADR 0028)
    without the extension passing an epoch.
    """

    def __init__(
        self, graph: Neo4jRepository | Neo4jTransaction, *, kinds: Mapping[str, ViewKind], namespace: str | None,
    ) -> None:
        super().__init__(graph, kinds=kinds)
        self._token_namespace = normalize_namespace(namespace)
        gate = self.read_gate_fence(namespace)
        self._token_epoch, self.erase_open = gate.epoch, bool(gate.erasing_ops)

    def _epoch(self, namespace: str | None, read_epoch: int | NewText | None) -> int | NewText:
        if read_epoch is not None:
            return read_epoch
        if normalize_namespace(namespace) != self._token_namespace:
            raise ValueError(
                "an extension may record a View only in its work token's namespace; "
                "pass read_epoch to write in another one"
            )
        return self._token_epoch

    # read_epoch is optional in these overrides: the token supplies it.
    def record(  # type: ignore[override]
        self, kind_name: str, *, subject: str, namespace: str | None = None,
        read_epoch: int | NewText | None = None, **payload: object,
    ) -> dict[str, Any]:
        return super().record(
            kind_name, subject=subject, namespace=namespace,
            read_epoch=self._epoch(namespace, read_epoch), **payload,
        )

    def record_timeline(  # type: ignore[override]
        self, *, namespace: str | None = None, read_epoch: int | NewText | None = None,
        **payload: object,
    ) -> dict[str, Any]:
        return super().record_timeline(
            namespace=namespace, read_epoch=self._epoch(namespace, read_epoch), **payload,
        )

    def record_counter(  # type: ignore[override]
        self, *, namespace: str | None = None, read_epoch: int | NewText | None = None,
        **payload: object,
    ) -> dict[str, Any]:
        return super().record_counter(
            namespace=namespace, read_epoch=self._epoch(namespace, read_epoch), **payload,
        )

    def record_scalar_state(  # type: ignore[override]
        self, *, namespace: str | None = None, read_epoch: int | NewText | None = None,
        **payload: object,
    ) -> dict[str, Any]:
        return super().record_scalar_state(
            namespace=namespace, read_epoch=self._epoch(namespace, read_epoch), **payload,
        )

    def record_scalar_history(  # type: ignore[override]
        self, *, namespace: str | None = None, read_epoch: int | NewText | None = None,
        **payload: object,
    ) -> dict[str, Any]:
        return super().record_scalar_history(
            namespace=namespace, read_epoch=self._epoch(namespace, read_epoch), **payload,
        )

    def record_metric(  # type: ignore[override]
        self, *, namespace: str | None = None, read_epoch: int | NewText | None = None,
        **payload: object,
    ) -> dict[str, Any]:
        return super().record_metric(
            namespace=namespace, read_epoch=self._epoch(namespace, read_epoch), **payload,
        )


class RuntimeExtensions:
    """Validate the complete batch before constructing the runtime."""

    def __init__(self, extensions: tuple[ProjectionExtension, ...]) -> None:
        kinds = dict(ViewRepository.KINDS)
        definitions = [SCALAR_STATE_PROJECTION]
        for extension in extensions:
            if not isinstance(extension, ProjectionExtension):
                raise TypeError("extensions must contain ProjectionExtension values")
            label = getattr(extension.definition, "definition_id", None) or repr(extension.definition)
            # Exactly int: bool and IntEnum members are refused, so a flag or an enum from another
            # contract cannot pass as a version number.
            if type(extension.extension_api) is not int:
                raise TypeError(
                    f"extension {label!r}: extension_api must be an int, "
                    f"got {type(extension.extension_api).__name__}"
                )
            if extension.extension_api != EXTENSION_API_VERSION:
                raise ValueError(
                    f"extension {label!r} declares extension_api {extension.extension_api}; "
                    f"this Menhir implements extension_api {EXTENSION_API_VERSION}"
                )
            if not isinstance(extension.definition, ProjectionDefinition):
                raise TypeError("extension definition must be a ProjectionDefinition")
            if not isinstance(extension.view_kind, ViewKind) or not callable(extension.materialize):
                raise TypeError("extension requires a ViewKind and a callable materializer")
            callback = extension.materialize
            if _is_async(callback):
                raise TypeError("extension materializer must be synchronous")
            if not isinstance(extension.semantic_hash, str) or not extension.semantic_hash.strip():
                raise ValueError("extension requires a non-blank semantic_hash")
            policy = extension.on_retained_work
            if policy is not None and (not callable(policy) or _is_async(policy)):
                raise TypeError("on_retained_work must be a synchronous callable or None")
            read_fields = getattr(extension.view_kind, "read_fields", None)
            if not isinstance(read_fields, str) or not read_fields.strip():
                raise ValueError("extension View kind requires non-blank read_fields")
            name = getattr(extension.view_kind, "name", None)
            if name != extension.definition.output_view_kind:
                raise ValueError("extension View kind must match its projection output kind")
            if name in kinds:
                raise ValueError(f"View kind {name!r} is already registered")
            kinds[name] = extension.view_kind
            definitions.append(extension.definition)
        ProjectionRegistry(definitions)
        self.view_kinds = MappingProxyType(kinds)
        self._extensions = tuple(extensions)

    def __bool__(self) -> bool:
        return bool(self._extensions)

    def view_repository(self, graph: Neo4jRepository | Neo4jTransaction) -> ViewRepository:
        return build_view_repository(graph, extensions=self)

    def projection_workers(self) -> tuple[ProjectionWorkerRegistration, ...]:
        def bind(extension: ProjectionExtension) -> ProjectionWorkerRegistration:
            def materialize(tx: Neo4jTransaction, token: ProjectionWorkToken) -> str:
                resolve_graph_extensions(self, bind=True)
                views = ExtensionViewRepository(
                    tx, kinds=self.view_kinds, namespace=token.target.namespace)
                # A removal copies no text, so only a target that is still present waits.
                if token.target_present and views.erase_open:
                    raise CopyFenced("erasing_ops")
                return extension.materialize(views, token)

            return ProjectionWorkerRegistration(
                extension.definition, materialize,
                semantic_hash=extension.semantic_hash.strip(),
                on_retained_work=extension.on_retained_work,
            )

        return tuple(bind(extension) for extension in self._extensions)


def _is_async(callback: Callable[..., object]) -> bool:
    return any(iscoroutinefunction(fn) or isasyncgenfunction(fn) for fn in (callback, callback.__call__))


_UNBOUND = object()
_process_registry: RuntimeExtensions | None | object = _UNBOUND
_registry_lock = Lock()


def resolve_graph_extensions(
    extensions: RuntimeExtensions | None = None, *, bind: bool = False,
) -> RuntimeExtensions | None:
    """Resolve the one registry used by graph surfaces for the process lifetime."""
    if extensions is not None and not isinstance(extensions, RuntimeExtensions):
        raise TypeError("graph surfaces require a validated RuntimeExtensions registry")
    requested = extensions or None
    global _process_registry
    with _registry_lock:
        if _process_registry is _UNBOUND:
            if bind:
                _process_registry = requested
            return requested
        if requested is not None and requested is not _process_registry:
            raise ValueError("the process already has a different runtime extension registry")
        assert _process_registry is None or isinstance(_process_registry, RuntimeExtensions)
        return _process_registry
