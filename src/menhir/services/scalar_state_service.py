"""ScalarState + ScalarHistory fold/rebuild orchestration.

`rebuild_scalar_state(subject_uuid)` reads the entity's CURRENT, fully-bound :TypedAssertion rows,
runs the pure deterministic fold (`domain.scalar_state_fold.fold_assertions`), and AUTHORITATIVELY
upserts one kind='scalar_state' View per non-abstained slot via `record_scalar_state` (which writes
in projection-authoritative mode: it bypasses the incremental LWW guard so a correction can move the
current value backward in time, and fully re-renders derived fields). It then reconciles: any current
View whose slot is absent from the freshly-folded desired set is retired. Because the same pure fold
backs both the live ingest path and this replay, rebuilding from the durable log reproduces the live
View exactly.

`rebuild_scalar_history(subject_uuid)` reads the same materializable assertions and builds advisory,
ordered scalar_history Views per slot — including delta-only slots that scalar_state correctly
refuses to ground. See `domain.scalar_history.build_history`.

`rebuild_scalar_projections(subject_uuid)` is the coordinator: it runs both enabled projections and
clears projection_pending only after all succeed. Callers that need both projections rebuilt should
prefer this method. The individual methods remain as compatibility entrypoints.

Authority's source of truth is the EVENT LOG, read at recall time via `current_authority()` (the
weakest-contributor effective tier per slot) — never the View's stamped audit receipt. The receipt is
a best-effort snapshot kept fresh for observability; Piece D must resolve authority through
`current_authority()`, not by trusting node props.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol

from menhir.domain.assertion_operations import is_counting_occurrence, is_listed_in_history
from menhir.domain.exact_json import dumps_exact
from menhir.domain.scalar_changes import EntityValues, slot_changes
from menhir.domain.scalar_history import MALFORMED_VALID_AT, build_history
from menhir.domain.scalar_state_fold import Expiry, FoldResult, fold_assertions
from menhir.infrastructure import consolidation_audit as _audit
from menhir.clock import utc_now_iso as _utc_now_iso

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.scalar_state_service.
from menhir.services.scalar_state_service_core import (
    logger, _AssertionSource, _ViewSink, _slot_of_view, _retirement_reason, _blocked_slots, _count_match_audit, _evaluation_time, _projection_complete,
)
from menhir.services.scalar_state_service_rebuild import ScalarRebuildMixin
from menhir.services.scalar_state_service_repair import ScalarRepairMixin
from menhir.services.scalar_state_service_reconcile import ScalarReconcileMixin

__all__ = [
    'logger',
    '_AssertionSource',
    '_ViewSink',
    '_slot_of_view',
    '_retirement_reason',
    '_blocked_slots',
    '_count_match_audit',
    '_evaluation_time',
    '_projection_complete',
    'ScalarStateService',
    'annotations',
    'json',
    'logging',
    'datetime',
    'timezone',
    'Decimal',
    'Any',
    'Protocol',
    'is_counting_occurrence',
    'is_listed_in_history',
    'dumps_exact',
    'MALFORMED_VALID_AT',
    'build_history',
    'Expiry',
    'FoldResult',
    'fold_assertions',
    '_audit',
    '_utc_now_iso',
]


class ScalarStateService(
    ScalarRebuildMixin,
    ScalarRepairMixin,
    ScalarReconcileMixin,
):
    """Fold durable assertions into ScalarStateViews and rebuild them deterministically."""

    def __init__(
        self, assertions: _AssertionSource, views: _ViewSink, *,
        scalar_history_enabled: bool = False, counting_enabled: bool = True,
        count_match: bool = False,
    ) -> None:
        self._assertions = assertions
        self._views = views
        self._scalar_history_enabled = scalar_history_enabled
        self._counting_enabled = counting_enabled
        # Unit 4R fold mode. Every rebuild path builds this service through the adapter, so one
        # setting decides how every counted View is folded.
        self._count_match = bool(count_match) and counting_enabled

    @property
    def counting_enabled(self) -> bool:
        return self._counting_enabled

    @property
    def count_match(self) -> bool:
        return self._count_match

    def fold_entity(
        self, subject_uuid: str, *, namespace: str | None = None, as_of: datetime | None = None,
    ) -> FoldResult:
        """Pure read+fold (no writes): the current folded state per slot for an entity. Reads ONLY
        materializable (fully-bound, current) assertions — a binding_pending row must never
        materialize a View. `namespace` (C.4.4) scopes the fold to ONE silo so it never mixes two
        tenants' assertions sharing a subject_uuid; None = all (unchanged behavior). `as_of` (Phase B)
        is the evaluation time: future assertions (`valid_at > as_of`) are ignored; None = NO time filter
        (a pure set-fold). Rebuilds and the authority/expiry reads resolve now(UTC) before calling."""
        rows = self._assertions.materializable_assertions_for_entity(subject_uuid, namespace=namespace)
        return fold_assertions(rows, as_of=as_of, include_occurrences=self._counting_enabled,
                               count_match=self._count_match)

    def entity_values(
        self, subject_uuid: str, *, namespace: str | None = None, as_of: datetime | None = None,
    ) -> EntityValues:
        """Pure read+fold+changes (no writes, no View access): one materializable read, then the
        same fold as `fold_entity` plus the per-slot change history over the SAME rows."""
        rows = self._assertions.materializable_assertions_for_entity(
            subject_uuid, namespace=namespace, read_guarded=True)
        result = fold_assertions(rows, as_of=as_of, include_occurrences=self._counting_enabled,
                                 count_match=self._count_match)
        changes = slot_changes(rows, as_of=as_of)
        return EntityValues(result=result, changes=changes, rows=rows)

    def current_authority(
        self, subject_uuid: str, *, namespace: str | None = None, as_of: datetime | None = None,
    ) -> dict[tuple[str, str, str, str], str]:
        """Read-time authority SSOT: the EFFECTIVE evidence tier per slot, computed from the current
        event log (not the View's stamped snapshot). Piece D reads authority through THIS, so a
        stale receipt on a node can never grant authority the fold does not currently support."""
        # Authority is always a real-time read unless the caller explicitly asks for another lens.
        # Never let as_of=None mean "fold the future" at this boundary (G19).
        result = self.fold_entity(
            subject_uuid, namespace=namespace, as_of=as_of or datetime.now(timezone.utc))
        return {
            (s.attribute, s.scope, s.value_kind, s.unit): s.effective_tier
            for s in result.states
        }

    def current_expiries(
        self, subject_uuid: str, *, namespace: str | None = None, as_of: datetime | None = None,
    ) -> dict[tuple[str, str, str, str], "Expiry"]:
        """Read-time expiry SSOT (G13): the Expiry per slot whose value has ENDED with no current
        replacement ("I used to X"). Mirrors current_authority; keyed by (attribute, scope, value_kind,
        unit). An expired slot has NO current View by design (the fold retires it), so recall surfaces
        the EXPIRY VERDICT (last-known value + date + current-UNKNOWN) instead of letting the old
        observations read as current."""
        result = self.fold_entity(
            subject_uuid, namespace=namespace, as_of=as_of or datetime.now(timezone.utc))
        return {
            (e.slot_key[1], e.slot_key[2], e.slot_key[3], e.slot_key[4]): e
            for e in result.expiries
        }
