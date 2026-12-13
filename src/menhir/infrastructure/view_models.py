"""View — the ONE supersedable, recallable node shape behind write-time consolidation.

Event -> Fold -> View. A View is materialized query-sufficient state: a stamped :Entity that
recall treats exactly like an ingested memory (the "stamp like ingest" invariant), carrying at
most one CURRENT version per key, older versions kept and linked by SUPERSEDES.

There is ONE View node shape and a growing set of *kinds*, distinguished ONLY by their value slot:
  - kind='counter'  (QuantState)  value is a scalar          -> "failed 4 times"     (view_value)
  - kind='timeline'               value is an ordered list   -> "what happened, when" (view_payload)

## SSOT: the repository owns what is SHARED; a ViewKind owns what is per-kind — both directions.

`ViewRepository._write_version` is the single writer of the shared machinery: recall stamps,
supersession (`view_current`/`SUPERSEDES`/`expired_at`, old kept), MENTIONS provenance, `view_key`
keying, `view_sig` idempotency. It never knows what a "counter" or a "timeline" IS.

A `ViewKind` is the single source of truth for one memory type — its value slot, retrieval surface,
signature, AND read projection, so "what a counter is" is defined in exactly one place instead of
smeared across a record_ method and a fetch_ method. Adding a memory type = **one new ViewKind
subclass** registered in `ViewRepository.KINDS`, with zero changes to the write core. That is the
code expression of the invariant: a new memory type = a new fold + a new value slot, never a new
node type.

INVARIANT — "if it should be recalled, it must be stamped like ingest stamps it":
This writer bypasses graphiti's add_episode, so every View version must reproduce ingest's full
stamping (namespace stamped, scope=PERSISTENT, name+name_embedding) or recall silently drops it.
Those stamps live in `_write_version` so every kind is stamped identically — the reason recall
needs no per-kind code (`recall_service` never references `view_kind`).

Back-compat: counter nodes still carry `is_quantstate:true` + the `qs_*` mirror props, and reads
fall back to `qs_key`/`qs_current`, so counters written by the pre-View writer keep superseding with
no migration. QuantStateRepository is a thin alias of this class.
"""

from __future__ import annotations

import hashlib
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any
from uuid import uuid4

from menhir.domain.exact_json import dumps_exact
from menhir.domain.temporal import parse_iso8601
from menhir.domain.typed_assertion import VALUE_KINDS as DOMAIN_VALUE_KINDS, normalize_scalar

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.view_models.
from menhir.infrastructure.view_models_core import (
    _Neo4jConstraintError, logger, _COUNT_TOKEN, _SHARED_STAMPS, _CLASS_LABELS, _dumps_payload, ViewClass, ViewAudience, _label_for, ViewKind, normalize_history_entry, _now, _normalize_episode_uuids, _checked_template, _log_missing_episodes, _is_older, _fmt, _day, _counter_summary, _counter_retrieval_text, _timeline_surface, _normalize_entries, _timeline_sig, _render_timeline, _parse_dt,
)
from menhir.infrastructure.view_models_basic import CounterKind, TimelineKind, AdmissionAuditKind
from menhir.infrastructure.view_models_scalar import (
    _scalar_norm, _duration_seconds_endpoint_display, _scalar_display, ScalarStateKind, ScalarHistoryKind,
)

__all__ = [
    '_Neo4jConstraintError',
    'logger',
    '_COUNT_TOKEN',
    '_SHARED_STAMPS',
    '_dumps_payload',
    'ViewClass',
    'ViewAudience',
    '_CLASS_LABELS',
    '_label_for',
    'ViewKind',
    'CounterKind',
    'TimelineKind',
    'AdmissionAuditKind',
    '_scalar_norm',
    '_duration_seconds_endpoint_display',
    '_scalar_display',
    'ScalarStateKind',
    'ScalarHistoryKind',
    'normalize_history_entry',
    '_now',
    '_normalize_episode_uuids',
    '_checked_template',
    '_log_missing_episodes',
    '_parse_dt',
    '_is_older',
    '_fmt',
    '_day',
    '_counter_summary',
    '_counter_retrieval_text',
    '_timeline_surface',
    '_normalize_entries',
    '_timeline_sig',
    '_render_timeline',
    'annotations',
    'hashlib',
    'json',
    'logging',
    'ABC',
    'abstractmethod',
    'Mapping',
    'datetime',
    'timezone',
    'Decimal',
    'InvalidOperation',
    'Enum',
    'Any',
    'uuid4',
    'dumps_exact',
    'parse_iso8601',
    'DOMAIN_VALUE_KINDS',
    'normalize_scalar',
]
