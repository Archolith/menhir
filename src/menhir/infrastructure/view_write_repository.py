"""Generic View registration, version writing, and provenance persistence."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.cypher_dialect import FALKOR, CypherDialect, dialect_for
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.neo4j import Neo4jTransaction, SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.view_kind_registry import resolve_view_kinds
from menhir.infrastructure.view_models import (
    _COUNT_TOKEN,
    _SHARED_STAMPS,
    AdmissionAuditKind,
    CounterKind,
    ScalarHistoryKind,
    ScalarStateKind,
    TimelineKind,
    ViewClass,
    ViewKind,
    _checked_template,
    _counter_retrieval_text,
    _is_older,
    _label_for,
    _log_missing_episodes,
    _normalize_entries,
    _normalize_episode_uuids,
    _now,
    _timeline_surface,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.view_write_repository.
from menhir.infrastructure.view_write_repository_core import (
    logger, _LOST_UPDATE_PREFIX, _Neo4jConstraintError, ViewWriteConflict,
)
from menhir.infrastructure.view_write_repository_anchors import ViewWriteAnchorsMixin
from menhir.infrastructure.view_write_repository_write import ViewWriteVersionMixin
from menhir.infrastructure.view_write_repository_provenance import ViewWriteProvenanceMixin
from menhir.infrastructure.view_write_repository_fact_provenance import ViewWriteFactProvenanceMixin

__all__ = [
    '_Neo4jConstraintError',
    'logger',
    '_LOST_UPDATE_PREFIX',
    'ViewWriteConflict',
    'ViewWriteRepositoryMixin',
    'annotations',
    'hashlib',
    'json',
    'logging',
    'Mapping',
    'datetime',
    'timezone',
    'Any',
    'uuid4',
    'normalize_namespace',
    'FalkorLiteRepository',
    'encode_instant',
    'Neo4jTransaction',
    'SAGA_MUTATION_TIMEOUT_S',
    'resolve_view_kinds',
    '_COUNT_TOKEN',
    '_SHARED_STAMPS',
    'AdmissionAuditKind',
    'CounterKind',
    'ScalarHistoryKind',
    'ScalarStateKind',
    'TimelineKind',
    'ViewClass',
    'ViewKind',
    '_checked_template',
    '_counter_retrieval_text',
    '_is_older',
    '_label_for',
    '_log_missing_episodes',
    '_normalize_entries',
    '_normalize_episode_uuids',
    '_now',
    '_timeline_surface',
]


# `_COUNT_TOKEN` is the placeholder for the supporting-event count inside a kind's
# `summary_template`. Provenance refresh computes the count inside Cypher so the union remains
# atomic, then substitutes the count into the template in the same statement.

class ViewWriteRepositoryMixin(
    ViewWriteAnchorsMixin,
    ViewWriteVersionMixin,
    ViewWriteProvenanceMixin,
    ViewWriteFactProvenanceMixin,
):
    """Single writer for View :Entity nodes (all kinds). Direct Neo4j CRUD.

    The `_write_version` core stamps + supersedes + links provenance identically for every kind;
    the registered `ViewKind` supplies the kind name, value slot, surface, signature, and read
    projection. That split IS the "one View shape, many folds" claim, with each kind as its SSOT."""

    KINDS: dict[str, ViewKind] = {k.name: k for k in (
        CounterKind(), TimelineKind(), AdmissionAuditKind(), ScalarStateKind(),
        ScalarHistoryKind())}

    def __init__(
        self,
        neo4j: Any,
        *,
        kinds: Mapping[str, ViewKind] | None = None,
    ) -> None:
        self.neo4j = neo4j
        self.KINDS = resolve_view_kinds(self.KINDS, kinds)

    @property
    def _is_falkor_write_plan(self) -> bool:
        return bool(getattr(self.neo4j, "_is_falkor_write_plan", False))

    @property
    def _dialect(self) -> CypherDialect:
        """The Cypher the queries are written in. A FalkorDB write plan stages FalkorDB Cypher."""
        return FALKOR if self._is_falkor_write_plan else dialect_for(self.neo4j)

    @property
    def _is_falkor(self) -> bool:
        return self._dialect.native

    @property
    def _embedding_expression(self) -> str:
        return self._dialect.vector("$emb")

    def _instant_expression(self, parameter: str | None = None) -> str:
        if parameter:
            return self._dialect.instant_parameter(parameter)
        return self._dialect.now("view_now")

    def _execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if not isinstance(self.neo4j, FalkorLiteRepository):
            return self.neo4j.execute(query, *args, **kwargs)
        params = dict((args[0] if args else kwargs.get("params")) or {})
        params["view_now"] = encode_instant(datetime.now(timezone.utc))
        for name in ("now", "valid_at", "after", "before"):
            if params.get(name) is not None:
                params[name] = encode_instant(params[name])
        if args:
            return self.neo4j.execute(query, params, *args[1:], **kwargs)
        return self.neo4j.execute(query, **{**kwargs, "params": params})

    def _execute_view_mutation(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # An explicit transaction inherits its owner's timeout. Neo4j only
        # accepts the per-query timeout on the auto-commit path.
        if isinstance(self.neo4j, Neo4jTransaction):
            return self.neo4j.execute(query, params)
        return self._execute(query, params, timeout_s=SAGA_MUTATION_TIMEOUT_S)

    @staticmethod
    def _key(namespace: str | None, subject: str, discriminator: str,
             *, subject_uuid: str | None = None) -> str:
        """Build the view_key. Identity is the text subject by default (every existing kind); when
        `subject_uuid` is supplied (scalar_state), the resolved entity UUID is the identity segment
        instead, so the key is entity-anchored, not text-anchored. A present-but-blank UUID is a bug
        (never silently fall back to text keying — that would recreate the rejected lexical sidecar)."""
        # Keep the persisted View identity byte-compatible with deployed rows.  Logical default
        # aliases are unified by tenant-scope reads and the namespace fence, but changing this
        # segment from ``default`` to ``""`` needs a staged data migration; doing it in the shared
        # writer would otherwise create a second current View beside an existing ``default::`` row.
        ns = (namespace or "").strip()
        if subject_uuid is not None:
            ident = subject_uuid.strip()
            if not ident:
                raise ValueError("subject_uuid must be non-blank when provided (scalar-state identity)")
            subj_seg = ident.lower()
        else:
            subj_seg = subject.strip().lower()
        return f"{ns}::{subj_seg}::{discriminator.strip().lower()}"

    def _kind_key(
        self, kind: ViewKind, namespace: str | None, subject: str, payload: dict[str, Any],
        *, subject_uuid: str | None = None,
    ) -> str:
        discriminator = kind.key_discriminator(payload)
        if kind.name in ViewWriteRepositoryMixin.KINDS:
            return self._key(namespace, subject, discriminator, subject_uuid=subject_uuid)
        identity = (subject_uuid if subject_uuid is not None else subject).strip().lower()
        if subject_uuid is not None and not identity:
            raise ValueError("subject_uuid must be non-blank when provided")
        # Built-in keys always contain the legacy separator. Extension keys
        # have their own format and include the kind and each identity field.
        parts = [kind.name, normalize_namespace(namespace), identity, discriminator.strip().lower()]
        digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()
        return f"extension:{digest}"

    @staticmethod
    def retrieval_text(subject: str, counter: str, value: float) -> str:
        """Counter BM25/embedding surface (kept as a static for callers that pre-embed it)."""
        return _counter_retrieval_text(subject, counter, value)

    @staticmethod
    def _timeline_surface(subject: str, entries: list[dict[str, Any]]) -> str:
        return _timeline_surface(subject, _normalize_entries(entries))
