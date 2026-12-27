"""Allow-list filter for the optional audit-log detail payloads.

Guarantees that a stored details dict carries only known audit keys with validated
scalar, list and nested shapes: memory values and source text (for example a
``value``, ``stated_span`` or ``content`` key) are not allow-listed and never pass.
It builds new objects, never mutates the input, and never raises: any internal
failure, or an empty result, returns None (no details).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from functools import partial

from menhir.domain.assertion_operations import ASSERTION_OPERATIONS
from menhir.domain.typed_assertion import EVIDENCE_TIERS, TIME_BASES, VALUE_KINDS

_INVALID = object()

_ID_RE = re.compile(r"[A-Za-z0-9_.:-]+")
_QUERY_REF_RE = re.compile(r"sha256:[0-9a-f]{12} len=\d+")
_SOURCE_RE = re.compile(r"[a-z0-9_-]{1,64}")
_VERSION_RE = re.compile(r"[A-Za-z0-9_.+:-]{1,64}")
_ERROR_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_SNAKE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")

_KINDS: frozenset[str] = frozenset({"as_of", "expiry", "current"})
_STAGES: frozenset[str] = frozenset({"authority", "observation"})
_INTENTS: frozenset[str] = frozenset({
    "current_state", "history", "previous_value", "comparison", "ambiguous",
})
_GATES: frozenset[str] = frozenset({
    "candidate", "evidence", "overlap", "pass", "query_intent", "slot", "subject", "uniqueness",
})
_REASONS: frozenset[str] = frozenset({
    "no_anchor", "ambiguous_anchor", "delta_on_range", "routine_only", "not_countable",
    "invalid_amount", "no_valid_entries", "malformed_valid_at",
})

#: every reason string that can reach a drop callback (extraction and audit drop seams).
DROP_REASONS: frozenset[str] = frozenset({
    # extraction row validation
    "not_an_object",
    "missing_required_field",
    "bad_attribute_or_operation",
    "bad_value_kind",
    "bad_optional_field",
    "bad_episode_index",
    "unresolvable_episode",
    "occurrence_kind_not_countable",
    "bad_importance",
    "value_failed_validation",
    "value_not_in_span",
    "money_currency_unresolved",
    "duration_unit_unresolved",
    "measurement_unit_unresolved",
    "clock_time_unresolved",
    "boolean_source_mismatch",
    "malformed_when",
    "span_not_uniquely_located",
    "count_value_unresolved",
    "occurrence_not_happened",
    "hedged_value",
    "ended_state",
    # activity scalar admission
    "activity_modal_or_hypothetical",
    "activity_event_bounded_occurrence",
    "activity_single_occurrence",
    # source mismatch helper
    "negated_value",
    # temporal disposition (prefixed by the extractor)
    "temporal_bounded_unsupported",
    "temporal_past_only",
    "temporal_date_conflict",
    "temporal_future_unresolved",
    "temporal_unresolved_date",
    # response / envelope parsing
    "malformed_json",
    "not_a_json_array",
    "bad_episode_envelope",
    "duplicate_episode_envelope",
    "episode_envelope_mismatch",
    "missing_episode_envelope",
    # proposer / reviewer experiment
    "bad_claim_id",
    "duplicate_claim_id",
    "unknown_claim_id",
    "bad_verdict",
    "supported_without_valid_reading",
})


def _match_str(value: object, pattern: re.Pattern[str]) -> object:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return _INVALID


def _as_id(value: object) -> object:
    if isinstance(value, str) and len(value) <= 128 and _ID_RE.fullmatch(value):
        return value
    return _INVALID


def _as_id_list(value: object) -> object:
    if not isinstance(value, (list, tuple)):
        return _INVALID
    out: list[object] = []
    for item in value:
        if isinstance(item, str) and len(item) <= 128 and _ID_RE.fullmatch(item):
            out.append(item)
    return out


def _as_int(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return _INVALID


def _as_int_list(value: object) -> object:
    if not isinstance(value, (list, tuple)):
        return _INVALID
    out: list[object] = []
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            out.append(item)
    return out


def _as_float(value: object) -> object:
    if isinstance(value, bool):
        return _INVALID
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return _INVALID


def _as_bool(value: object) -> object:
    if isinstance(value, bool):
        return value
    return _INVALID


def _as_namespace(value: object) -> object:
    if isinstance(value, str):
        return value
    return _INVALID


def _as_namespaces(value: object) -> object:
    if not isinstance(value, (list, tuple)):
        return _INVALID
    out: list[object] = []
    for item in value:
        if not isinstance(item, str):
            return _INVALID
        out.append(item)
    return out


def _member(value: object, *, allowed: frozenset[str] | tuple[str, ...]) -> object:
    if isinstance(value, str) and value in allowed:
        return value
    return _INVALID


def _as_query_ref(value: object) -> object:
    return _match_str(value, _QUERY_REF_RE)


def _as_source(value: object) -> object:
    return _match_str(value, _SOURCE_RE)


def _as_version(value: object) -> object:
    return _match_str(value, _VERSION_RE)


def _as_error_type(value: object) -> object:
    return _match_str(value, _ERROR_TYPE_RE)


def _as_by_reason(value: object) -> object:
    if not isinstance(value, Mapping):
        return _INVALID
    out: dict[str, object] = {}
    other_total = 0
    has_other = False
    for key, count in value.items():
        if isinstance(count, bool) or not isinstance(count, int):
            continue
        if isinstance(key, str) and _SNAKE_RE.fullmatch(key) and key in DROP_REASONS:
            out[key] = count
        else:
            other_total += count
            has_other = True
    if has_other:
        out["other"] = other_total
    return out


def _filter_mapping(
    source: Mapping[object, object],
    rules: Mapping[str, Callable[[object], object]],
) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in source.items():
        if not isinstance(key, str):
            continue
        rule = rules.get(key)
        if rule is None:
            continue
        if value is None:
            out[key] = None
            continue
        result = rule(value)
        if result is not _INVALID:
            out[key] = result
    return out


def _dict_list(value: object, *, rules: Mapping[str, Callable[[object], object]]) -> object:
    if not isinstance(value, (list, tuple)):
        return _INVALID
    out: list[object] = []
    for item in value:
        if isinstance(item, Mapping):
            out.append(_filter_mapping(item, rules))
    return out


_PROPOSAL_RULES: dict[str, Callable[[object], object]] = {
    "source_key": _as_id,
    "episode_uuid": _as_id,
    "span_start": _as_int,
    "span_end": _as_int,
    "value_kind": partial(_member, allowed=VALUE_KINDS),
    "operation": partial(_member, allowed=ASSERTION_OPERATIONS),
}

_SAMPLE_RULES: dict[str, Callable[[object], object]] = {
    "sample": _as_int,
    "kept": _as_int,
    "truncated": _as_int,
    "proposals": partial(_dict_list, rules=_PROPOSAL_RULES),
}

_FAILED_SLOT_RULES: dict[str, Callable[[object], object]] = {
    "assertion_ids": _as_id_list,
    "error_type": _as_error_type,
}

_SAMPLES_RULE = partial(_dict_list, rules=_SAMPLE_RULES)
_PROPOSALS_RULE = partial(_dict_list, rules=_PROPOSAL_RULES)
_FAILED_SLOTS_RULE = partial(_dict_list, rules=_FAILED_SLOT_RULES)

_RULES: dict[str, Callable[[object], object]] = {
    # ids
    "subject_uuid": _as_id,
    "episode_uuid": _as_id,
    "source_key": _as_id,
    "assertion_id": _as_id,
    "view_uuid": _as_id,
    "uuid": _as_id,
    "candidate_uuid": _as_id,
    "original_uuid": _as_id,
    "new_uuid": _as_id,
    "absorbed_uuid": _as_id,
    "split_op_id": _as_id,
    "merge_op_id": _as_id,
    "unmerge_op_id": _as_id,
    # id lists
    "assertion_ids": _as_id_list,
    "malformed_assertion_ids": _as_id_list,
    "candidate_uuids": _as_id_list,
    "row_candidate_uuids": _as_id_list,
    "suppressed": _as_id_list,
    "rebuilt_uuids": _as_id_list,
    "stale_by": _as_id_list,
    # namespace text
    "namespace": _as_namespace,
    "namespaces": _as_namespaces,
    # integer counts
    "k": _as_int,
    "episodes": _as_int,
    "kept": _as_int,
    "dropped": _as_int,
    "candidates": _as_int,
    "rows": _as_int,
    "row_count": _as_int,
    "rebound": _as_int,
    "stranded": _as_int,
    "restored": _as_int,
    "retired_absorbed": _as_int,
    "retired_history": _as_int,
    "written": _as_int,
    "retired": _as_int,
    "abstained": _as_int,
    "expired": _as_int,
    "stale_skipped": _as_int,
    "stale_count": _as_int,
    "related_stale_count": _as_int,
    "entry_count": _as_int,
    "payload_entry_count": _as_int,
    "omitted_entry_count": _as_int,
    "observations_added": _as_int,
    "authority_annotations": _as_int,
    "absent_votes": _as_int,
    "conflicted_votes": _as_int,
    "llm_calls": _as_int,
    "scalar_llm_calls": _as_int,
    # scalar consolidation run result
    "scalar_repair_refused": _as_int,
    "scalar_namespaces_dirty": _as_int,
    "scalar_namespaces_processed": _as_int,
    "scalar_namespaces_failed": _as_int,
    "scalar_namespaces_erase_refused": _as_int,
    "scalar_rebuilds_failed": _as_int,
    "scalar_batches": _as_int,
    "scalar_states_written": _as_int,
    "scalar_advisory": _as_int,
    "scalar_evidence_rows": _as_int,
    "scalar_decisions": _as_int,
    "scalar_assertions_committed": _as_int,
    "scalar_assertions_persisted": _as_int,
    "scalar_binding_mismatched": _as_int,
    "scalar_views_rebuilt": _as_int,
    "scalar_counters_retired": _as_int,
    "scalar_prior_version_carried": _as_int,
    "scalar_prior_version_retired": _as_int,
    "scalar_repaired": _as_int,
    "scalar_repair_pending": _as_int,
    "scalar_delete_repaired": _as_int,
    "scalar_delete_repair_failed": _as_int,
    "scalar_due_claimed": _as_int,
    "scalar_recon_repaired": _as_int,
    "scalar_orphans_repaired": _as_int,
    "scalar_orphans_unresolved": _as_int,
    # counting consolidation run result
    "counting_namespaces_dirty": _as_int,
    "counting_namespaces_processed": _as_int,
    "counting_namespaces_failed": _as_int,
    "counting_namespaces_busy": _as_int,
    "counting_namespaces_fenced": _as_int,
    "counting_namespaces_erase_refused": _as_int,
    "counting_rebuilds_failed": _as_int,
    "counting_batches": _as_int,
    "counting_occurrences_stored": _as_int,
    "counting_evidence_rows": _as_int,
    "counting_advisory": _as_int,
    "counting_llm_calls": _as_int,
    "counting_reversion_carried": _as_int,
    "counting_decided_counted": _as_int,
    "counting_decided_uncertain": _as_int,
    "counting_decided_repeat": _as_int,
    "counting_decided_same_event": _as_int,
    "counting_decided_swapped": _as_int,
    "counting_decided_deferred": _as_int,
    "counting_gate_dropped": _as_int,
    # counting flag sweep result
    "counting_sweep_namespaces": _as_int,
    "counting_sweep_subjects_rebuilt": _as_int,
    "counting_sweep_failed": _as_int,
    "counting_sweep_refused": _as_int,
    # int list
    "vote_counts": _as_int_list,
    # floats
    "agreement": _as_float,
    "scalar_threshold": _as_float,
    # bools
    "no_proposal": _as_bool,
    "history_errored": _as_bool,
    "user_foundation": _as_bool,
    "tier_foundation": _as_bool,
    "scalar_state": _as_bool,
    "counting": _as_bool,
    # closed sets
    "value_kind": partial(_member, allowed=VALUE_KINDS),
    "operation": partial(_member, allowed=ASSERTION_OPERATIONS),
    "evidence_tier": partial(_member, allowed=EVIDENCE_TIERS),
    "effective_tier": partial(_member, allowed=EVIDENCE_TIERS),
    "time_basis": partial(_member, allowed=TIME_BASES),
    "kind": partial(_member, allowed=_KINDS),
    "stage": partial(_member, allowed=_STAGES),
    "intent": partial(_member, allowed=_INTENTS),
    "gate": partial(_member, allowed=_GATES),
    "reason": partial(_member, allowed=_REASONS),
    # bounded text shapes
    "query_ref": _as_query_ref,
    "source": _as_source,
    "scalar_perceiver_version": _as_version,
    "counting_perceiver_version": _as_version,
    "error_type": _as_error_type,
    # nested shapes
    "samples": _SAMPLES_RULE,
    "proposals": _PROPOSALS_RULE,
    "by_reason": _as_by_reason,
    "failed_slots": _FAILED_SLOTS_RULE,
}


def filter_audit_details(payload: object) -> dict[str, object] | None:
    """Return a newly-built allow-listed copy of an audit detail payload, or None."""
    try:
        if not isinstance(payload, Mapping):
            return None
        filtered = _filter_mapping(payload, _RULES)
    except Exception:
        return None
    return filtered or None


__all__ = ["DROP_REASONS", "filter_audit_details"]
