"""Internal definition-aware dispatch coordinator for lifecycle-owned projection work.

This module is the shared commit coordination core behind domain facades such as the scalar
projection reconciler. It is deliberately internal: only core hosts may construct it, because it
wires trusted core materializers into the lifecycle commit seam. Registration in a
``ProjectionRegistry`` alone does not grant execution - an explicit trusted materializer must also
be supplied for the definition, and unsupported work is rejected, never certified.

Recovery via :meth:`ProjectionReconciler.drain_pending` dispatches one bounded existing pending
batch without dirtying again, returning successes alongside per-token failure records so one bad
generation cannot block the rest of its batch. The coordinator never acknowledges failed work;
the repository owns pending state;
a bounded read is not an exhaustive drain or a freshness proof.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from menhir.domain.projection import ProjectionRegistry
from menhir.domain.projection_lifecycle import (
    ProjectionFreshnessCertificate,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
)

__all__ = [
    "ProjectionDrainBatch",
    "ProjectionReconciler",
    "ProjectionReconciliation",
    "ProjectionReconciliationFailure",
]


class _ProjectionMaterializer(Protocol):
    """Transaction-scoped callback used by lifecycle certification."""

    def __call__(self, tx: Any, token: ProjectionWorkToken) -> str: ...


class _ProjectionLifecycle(Protocol):
    """Minimal lifecycle capability required by generic commit coordination."""

    def commit(
        self,
        token: ProjectionWorkToken,
        *,
        derivation_id: str,
        materialize: _ProjectionMaterializer,
    ) -> ProjectionFreshnessCertificate: ...

    def pending(
        self,
        *,
        limit: int = 100,
        definition_id: str | None = None,
    ) -> tuple[ProjectionWorkToken, ...]: ...


DerivationIdFactory = Callable[[str, ProjectionWorkToken], str]


def _require_token(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return value.strip()


def _default_derivation_id(operation_id: str, token: ProjectionWorkToken) -> str:
    """Hash a structured, unambiguous identity document for one exact work generation.

    The JSON document avoids concatenation collisions between field boundaries and includes the
    definition version so distinct semantic versions derive distinct identifiers.
    """

    document = {
        "algorithm": "projection-reconcile-v1",
        "definition_id": token.definition_id,
        "definition_version": token.definition_version,
        "generation": token.generation,
        "operation_id": operation_id,
        "work_key": token.work_key,
    }
    material = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


@dataclass(frozen=True)
class ProjectionReconciliation:
    """One exact lifecycle generation successfully materialized and certified."""

    token: ProjectionWorkToken
    certificate: ProjectionFreshnessCertificate

    def __post_init__(self) -> None:
        if not isinstance(self.token, ProjectionWorkToken):
            raise TypeError("token must be a ProjectionWorkToken")
        if not isinstance(self.certificate, ProjectionFreshnessCertificate):
            raise TypeError("certificate must be a ProjectionFreshnessCertificate")
        if self.certificate.definition_id != self.token.definition_id:
            raise ValueError("certificate definition does not match work token")
        if self.certificate.definition_version != self.token.definition_version:
            raise ValueError("certificate definition version does not match work token")
        if self.certificate.target != self.token.target:
            raise ValueError("certificate target does not match work token")
        if self.certificate.generation != self.token.generation:
            raise ValueError("certificate generation does not match work token")
        if self.certificate.target_present != self.token.target_present:
            raise ValueError("certificate membership does not match work token")


@dataclass(frozen=True)
class ProjectionReconciliationFailure:
    """One pending token that could not be dispatched during bounded recovery."""

    token: ProjectionWorkToken
    error: str

    def __post_init__(self) -> None:
        if not isinstance(self.token, ProjectionWorkToken):
            raise TypeError("ProjectionReconciliationFailure.token must be a ProjectionWorkToken")
        if not isinstance(self.error, str) or not self.error:
            raise ValueError("ProjectionReconciliationFailure.error must be a non-empty string")


@dataclass(frozen=True)
class ProjectionDrainBatch:
    """Result of one bounded pending-work dispatch pass."""

    reconciled: tuple[ProjectionReconciliation, ...]
    failures: tuple[ProjectionReconciliationFailure, ...]


class ProjectionReconciler:
    """Dispatch existing lifecycle generations to trusted core materializers.

    Construction validates and snapshots the materializer mapping; the registry itself is immutable
    and shared. ``commit_tokens`` fences/materializes/certifies existing generations without
    advancing them and fails before any commit when a token names an unknown definition, a wrong
    definition version, or a definition without a supplied materializer.
    """

    def __init__(
        self,
        lifecycle: _ProjectionLifecycle,
        *,
        registry: ProjectionRegistry,
        materializers: Mapping[str, _ProjectionMaterializer],
        derivation_id_factory: DerivationIdFactory | None = None,
    ) -> None:
        if not isinstance(registry, ProjectionRegistry):
            raise TypeError("registry must be a ProjectionRegistry")
        if derivation_id_factory is not None and not callable(derivation_id_factory):
            raise TypeError("derivation_id_factory must be callable or None")
        if not isinstance(materializers, Mapping):
            raise TypeError("materializers must be a mapping")
        known_ids = {definition.definition_id for definition in registry.definitions}
        supplied: dict[str, _ProjectionMaterializer] = {}
        for definition_id, materializer in materializers.items():
            if definition_id not in known_ids:
                raise ValueError(f"materializer supplied for unknown definition {definition_id!r}")
            if not callable(materializer):
                raise TypeError(f"materializer for {definition_id!r} must be callable")
            supplied[definition_id] = materializer
        self._lifecycle = lifecycle
        self._registry = registry
        self._materializers: Mapping[str, _ProjectionMaterializer] = MappingProxyType(supplied)
        self._derivation_id_factory = (
            _default_derivation_id if derivation_id_factory is None else derivation_id_factory
        )

    def _derivation_id(self, operation_id: str, token: ProjectionWorkToken) -> str:
        return self._derivation_id_factory(operation_id, token)

    def _materializer_for(self, token: ProjectionWorkToken) -> _ProjectionMaterializer:
        if not isinstance(token, ProjectionWorkToken):
            raise TypeError("tokens must contain ProjectionWorkToken values")
        if token.definition_id not in self._registry:
            raise ValueError(f"unknown projection definition {token.definition_id!r}")
        definition = self._registry.get(token.definition_id)
        if definition.version != token.definition_version:
            raise ValueError(
                f"projection {token.definition_id!r} work targets version "
                f"{token.definition_version}, registered version is {definition.version}"
            )
        materializer = self._materializers.get(token.definition_id)
        if materializer is None:
            raise ValueError(
                f"no materializer is available for projection {token.definition_id!r}"
            )
        return materializer

    def _dispatch(
        self,
        token: ProjectionWorkToken,
        *,
        operation_id: str,
    ) -> ProjectionReconciliation:
        materializer = self._materializer_for(token)
        certificate = self._lifecycle.commit(
            token,
            derivation_id=self._derivation_id(operation_id, token),
            materialize=materializer,
        )
        return ProjectionReconciliation(token, certificate)

    def commit_tokens(
        self,
        tokens: Iterable[ProjectionWorkToken],
        *,
        operation_id: str,
    ) -> tuple[ProjectionReconciliation, ...]:
        """Fence/materialize/certify exact existing generations without advancing them again."""

        operation_id = _require_token("operation_id", operation_id)
        validated = tuple(tokens)
        for token in validated:
            self._materializer_for(token)
        return tuple(self._dispatch(token, operation_id=operation_id) for token in validated)

    def drain_pending(
        self,
        *,
        operation_id: str,
        limit: int = 100,
        definition_id: str | None = None,
    ) -> ProjectionDrainBatch:
        """Dispatch one bounded pending batch; failures stay repository-owned pending.

        Per-token failures - including unknown definitions, version mismatches, and missing
        materializers - are recorded and do not block the remaining tokens in this batch. Fatal
        exceptions are never swallowed. This is not an exhaustive drain and never dirties work
        again or clears pending markers itself.

        With ``definition_id``, the scope is validated as executable locally (registered definition
        with a supplied materializer) before any read, then forwarded to the lifecycle so foreign
        pending work cannot starve the batch. A scoped batch that returns work for another
        definition is a corruption error, never silently ignored. Unscoped drains remain a
        diagnostic bounded batch that reports unsupported work.
        """

        operation_id = _require_token("operation_id", operation_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        scoped = definition_id is not None
        if scoped:
            definition_id = _require_token("definition_id", definition_id)
            if definition_id not in self._registry:
                raise ValueError(f"unknown projection definition {definition_id!r}")
            if self._materializers.get(definition_id) is None:
                raise ValueError(
                    f"no materializer is available for projection {definition_id!r}"
                )
            tokens = self._lifecycle.pending(limit=limit, definition_id=definition_id)
            for token in tokens:
                if token.definition_id != definition_id:
                    raise ProjectionLifecycleCorruptionError(
                        "scoped drain returned work for a different definition "
                        f"{token.definition_id!r}"
                    )
        else:
            tokens = self._lifecycle.pending(limit=limit)
        reconciled: list[ProjectionReconciliation] = []
        failures: list[ProjectionReconciliationFailure] = []
        for token in tokens:
            try:
                reconciled.append(self._dispatch(token, operation_id=operation_id))
            except Exception as error:
                failures.append(
                    ProjectionReconciliationFailure(token, f"{type(error).__name__}: {error}")
                )
        return ProjectionDrainBatch(tuple(reconciled), tuple(failures))
