"""Allow-list filter for audit detail payloads -- pure, offline.

The filter is the single gate both optional audit logs run their details through before
storing: unknown keys and memory values/source text never survive, valid values do,
the input is never mutated, and a filter failure (or empty result) yields None.
"""

from __future__ import annotations

import copy
import functools
import json
import re
from pathlib import Path

from menhir.infrastructure import consolidation_audit as A
from menhir.infrastructure.audit_details import DROP_REASONS, filter_audit_details
from menhir.infrastructure.audit_trail import RECALL
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.infrastructure.telemetry.store import McpTelemetryStore


CANARY = "canary_leak!"

ID_KEYS = (
    "subject_uuid", "episode_uuid", "source_key", "assertion_id", "view_uuid", "uuid",
    "candidate_uuid", "original_uuid", "new_uuid", "absorbed_uuid", "split_op_id",
    "merge_op_id", "unmerge_op_id",
)

ID_LIST_KEYS = (
    "assertion_ids", "malformed_assertion_ids", "candidate_uuids", "row_candidate_uuids",
    "suppressed", "rebuilt_uuids", "stale_by",
)

INT_KEYS = (
    "k", "episodes", "kept", "dropped", "candidates", "rows", "row_count",
    "rebound", "stranded", "restored", "retired_absorbed", "retired_history",
    "written", "retired", "abstained", "expired", "stale_skipped", "entry_count",
    "payload_entry_count", "omitted_entry_count", "observations_added",
    "authority_annotations", "absent_votes", "conflicted_votes",
    "llm_calls", "scalar_llm_calls",
    # scalar consolidation run result
    "scalar_repair_refused", "scalar_namespaces_dirty", "scalar_namespaces_processed",
    "scalar_namespaces_failed", "scalar_namespaces_erase_refused",
    "scalar_rebuilds_failed", "scalar_batches", "scalar_states_written",
    "scalar_advisory", "scalar_evidence_rows", "scalar_decisions",
    "scalar_assertions_committed", "scalar_assertions_persisted",
    "scalar_binding_mismatched", "scalar_views_rebuilt", "scalar_counters_retired",
    "scalar_prior_version_carried", "scalar_prior_version_retired",
    "scalar_repaired", "scalar_repair_pending", "scalar_delete_repaired",
    "scalar_delete_repair_failed", "scalar_due_claimed", "scalar_recon_repaired",
    "scalar_orphans_repaired", "scalar_orphans_unresolved",
    # counting consolidation run result
    "counting_namespaces_dirty", "counting_namespaces_processed",
    "counting_namespaces_failed", "counting_namespaces_busy",
    "counting_namespaces_fenced", "counting_namespaces_erase_refused",
    "counting_rebuilds_failed", "counting_batches", "counting_occurrences_stored",
    "counting_evidence_rows", "counting_advisory", "counting_llm_calls",
    "counting_reversion_carried", "counting_decided_counted",
    "counting_decided_uncertain", "counting_decided_repeat",
    "counting_decided_same_event", "counting_decided_swapped",
    "counting_decided_deferred", "counting_gate_dropped",
    # counting flag sweep result
    "counting_sweep_namespaces", "counting_sweep_subjects_rebuilt",
    "counting_sweep_failed", "counting_sweep_refused",
)


def _valid_proposal() -> dict[str, object]:
    return {
        "source_key": "src_key_1",
        "episode_uuid": "episode-uuid",
        "span_start": 0,
        "span_end": 5,
        "value_kind": "money",
        "operation": "delta",
    }


def _valid_payload() -> dict[str, object]:
    payload: dict[str, object] = {}
    for key in ID_KEYS:
        payload[key] = "Abc_123:def.ghi-jkl"
    for key in ID_LIST_KEYS:
        payload[key] = ["id_one", "id.two:three"]
    for key in INT_KEYS:
        payload[key] = 3
    payload.update({
        "namespace": "Arbitrary caller namespace text / 123",
        "namespaces": ["ns_a", "ns b"],
        "vote_counts": [1, 2, 3],
        "agreement": 0.75,
        "scalar_threshold": 1,
        "no_proposal": False,
        "history_errored": False,
        "user_foundation": True,
        "tier_foundation": False,
        "scalar_state": True,
        "counting": False,
        "value_kind": "count",
        "operation": "absolute",
        "evidence_tier": "agent",
        "effective_tier": "user",
        "time_basis": "explicit",
        "kind": "as_of",
        "stage": "authority",
        "intent": "comparison",
        "gate": "uniqueness",
        "reason": "ambiguous_anchor",
        "query_ref": "sha256:0123456789ab len=42",
        "source": "counting-lane_1",
        "scalar_perceiver_version": "v1+x2+m",
        "counting_perceiver_version": "v2.1+m",
        "error_type": "ValueError",
        "samples": [{
            "sample": 0,
            "kept": 2,
            "truncated": 0,
            "proposals": [_valid_proposal()],
        }],
        "proposals": [_valid_proposal()],
        "by_reason": {"hedged_value": 2, "bad_episode_index": 1},
        "failed_slots": [{"assertion_ids": ["a1", "a2"], "error_type": "RuntimeError"}],
    })
    return payload


class _ExplodingItems(dict):
    """A Mapping whose items() raises, to prove the filter swallows internal failures."""

    def items(self):
        raise RuntimeError("items exploded")


def test_every_allowed_key_with_a_valid_value_survives():
    payload = _valid_payload()
    assert filter_audit_details(payload) == payload


def test_hostile_values_never_leak_canary():
    hostile = {
        CANARY: CANARY,  # unknown key
        "k": CANARY,  # string under a numeric key
        "episodes": 0,
        "agreement": True,  # bool is not a float
        "subject_uuid": (CANARY * 20)[:140],  # id longer than 128
        "uuid": "a" * 129,
        "episode_uuid": f"{CANARY} space",  # id with a space
        "episode_uuid": f"{CANARY} space",  # id with a space
        "assertion_ids": ["ok_id", CANARY, "a" * 129],
        "namespaces": ["ok", 7],  # non-str item rejects the whole list
        "namespace": 42,
        "vote_counts": [1, CANARY, True, 2],
        "value_kind": CANARY,
        "operation": CANARY,
        "evidence_tier": CANARY,
        "effective_tier": CANARY,
        "time_basis": CANARY,
        "kind": CANARY,
        "stage": CANARY,
        "intent": CANARY,
        "gate": CANARY,
        "reason": CANARY,
        "query_ref": CANARY,
        "source": CANARY,
        "scalar_perceiver_version": CANARY,
        "counting_perceiver_version": CANARY,
        "error_type": CANARY,
        "samples": [
            {
                "sample": 1,
                "kept": 2,
                "truncated": 0,
                CANARY: CANARY,
                "proposals": [
                    {
                        "source_key": "src_key_1",
                        "episode_uuid": "episode-uuid",
                        "span_start": 0,
                        "span_end": 4,
                        "value_kind": "count",
                        "operation": "absolute",
                        CANARY: CANARY,
                    },
                    {CANARY: CANARY},
                ],
            },
        ],
        "proposals": [
            {
                "source_key": CANARY,
                "episode_uuid": "episode-uuid",
                "span_start": True,
                "span_end": 4,
                "value_kind": CANARY,
                "operation": "absolute",
                CANARY: CANARY,
            },
        ],
        "failed_slots": [
            {"assertion_ids": ["ok", CANARY], "error_type": CANARY, CANARY: CANARY},
        ],
        "by_reason": {CANARY: 7, "hedged_value": 2},
    }
    result = filter_audit_details(hostile)
    assert result is not None
    assert CANARY not in json.dumps(result)
    assert "k" not in result
    assert "subject_uuid" not in result
    assert "episode_uuid" not in result
    assert "namespace" not in result
    assert "namespaces" not in result
    assert "value_kind" not in result
    assert "operation" not in result
    assert "reason" not in result
    assert "error_type" not in result
    assert result["episodes"] == 0
    assert result["assertion_ids"] == ["ok_id"]
    assert result["vote_counts"] == [1, 2]
    assert result["by_reason"] == {"hedged_value": 2, "other": 7}
    sample = result["samples"][0]
    assert sample["sample"] == 1 and sample["kept"] == 2 and sample["truncated"] == 0
    assert sample["proposals"] == [
        {
            "source_key": "src_key_1",
            "episode_uuid": "episode-uuid",
            "span_start": 0,
            "span_end": 4,
            "value_kind": "count",
            "operation": "absolute",
        },
        {},
    ]
    assert result["proposals"] == [{
        "episode_uuid": "episode-uuid",
        "span_end": 4,
        "operation": "absolute",
    }]
    assert result["failed_slots"] == [{"assertion_ids": ["ok"]}]


def test_id_boundary_and_tuple_id_list():
    assert filter_audit_details({"source_key": "a" * 128}) == {"source_key": "a" * 128}
    assert filter_audit_details({"source_key": "a" * 129}) is None
    assert filter_audit_details({"assertion_ids": ("a", "b")}) == {"assertion_ids": ["a", "b"]}


def test_bool_not_accepted_as_int_and_nonfinite_floats_rejected():
    payload = {"k": True, "episodes": 0, "agreement": True, "scalar_threshold": 0.5,
               "vote_counts": [True, 1]}
    assert filter_audit_details(payload) == {
        "episodes": 0, "scalar_threshold": 0.5, "vote_counts": [1],
    }
    assert filter_audit_details({"agreement": float("inf")}) is None
    assert filter_audit_details({"agreement": float("-inf")}) is None
    assert filter_audit_details({"agreement": 1}) == {"agreement": 1}


def test_none_preserved_and_empty_lists_stay_distinct():
    payload = {
        "stale_by": None,
        "rebuilt_uuids": [],
        "assertion_ids": None,
        "k": None,
        "namespaces": None,
        "samples": None,
        "proposals": None,
        "by_reason": None,
        "failed_slots": None,
    }
    result = filter_audit_details(payload)
    assert result == payload
    assert result["stale_by"] is None
    assert result["rebuilt_uuids"] == []


def test_empty_result_or_non_mapping_returns_none():
    assert filter_audit_details({}) is None
    assert filter_audit_details({"unknown_key": 1}) is None
    assert filter_audit_details(None) is None
    assert filter_audit_details([]) is None
    assert filter_audit_details("text") is None
    assert filter_audit_details(object()) is None


def test_input_not_mutated_and_result_uses_new_objects():
    payload = _valid_payload()
    payload[CANARY] = CANARY
    payload["samples"][0][CANARY] = CANARY
    before = copy.deepcopy(payload)
    result = filter_audit_details(payload)
    assert payload == before
    assert result is not payload
    assert result["samples"] is not payload["samples"]
    assert result["samples"][0] is not payload["samples"][0]
    assert result["proposals"] is not payload["proposals"]
    assert result["by_reason"] is not payload["by_reason"]


def test_internal_failure_returns_none_and_does_not_raise():
    assert filter_audit_details(_ExplodingItems({"k": 1})) is None
    assert filter_audit_details({"samples": [_ExplodingItems({"sample": 1})]}) is None


def test_by_reason_unknown_keys_summed_under_other():
    payload = {"by_reason": {
        "hedged_value": 2,
        "malformed_json": 1,
        "not_a_drop_reason": 4,
        "Heavily_Capitalised": 3,
        CANARY: 5,
        "non_int": "ignored",
        "bool_count": True,
    }}
    result = filter_audit_details(payload)
    assert result == {"by_reason": {
        "hedged_value": 2,
        "malformed_json": 1,
        "other": 12,
    }}
    assert CANARY not in json.dumps(result)


def test_drop_reasons_include_helper_and_parse_failure_reasons():
    for reason in ("value_not_in_span", "hedged_value", "negated_value",
                   "activity_modal_or_hypothetical", "malformed_json", "not_a_json_array"):
        assert reason in DROP_REASONS
    for non_reason in ("episode_reference", "learned_fallback"):
        assert non_reason not in DROP_REASONS


def test_literal_drop_reasons_from_services_are_allowed():
    services = Path(__file__).resolve().parents[1] / "src" / "menhir" / "services"
    files = sorted(services.glob("typed_scalar_rules_*.py")) + [
        services / "typed_scalar_proposer_reviewer.py",
    ]
    pattern = re.compile(r'\b(?:_drop|drop)\(\s*"([a-z0-9_]+)"')
    reasons: set[str] = set()
    for path in files:
        reasons.update(pattern.findall(path.read_text(encoding="utf-8")))
    assert "bad_episode_envelope" in reasons
    assert "supported_without_valid_reading" in reasons
    assert reasons <= DROP_REASONS


def test_every_gate_the_suppression_planner_names_is_kept():
    domain = Path(__file__).resolve().parents[1] / "src" / "menhir" / "domain"
    pattern = re.compile(
        r'(?:\b_advisory\(|AuthorityOutcome\.(?:ADVISORY|SUPPRESS),)\s*"([a-z_]+)"')
    gates: set[str] = set()
    for name in ("scalar_view_authority.py", "scalar_view_suppression.py"):
        gates.update(pattern.findall((domain / name).read_text(encoding="utf-8")))
    assert {"candidate", "pass", "slot"} <= gates
    for gate in sorted(gates):
        assert filter_audit_details({"gate": gate}) == {"gate": gate}


def test_consolidation_writer_calls_the_filter(monkeypatch, tmp_path: Path):
    store = McpTelemetryStore(tmp_path / "audit.db")
    monkeypatch.setattr(
        "menhir.infrastructure.consolidation_audit.record_lifecycle_event",
        functools.partial(record_lifecycle_event, store=store),
    )
    enabled_before = A.is_enabled()
    pass_before = A.current_pass_id()
    A.set_enabled(True)
    try:
        A.begin_pass("pass-filter")
        A.audit(
            "fold", "abstain",
            details={"mystery_key": "canaryfree942 text here", "assertion_ids": ["a-1"]},
        )
    finally:
        A.set_enabled(enabled_before)
        A._current_pass.set(pass_before)
    TELEMETRY_WRITER.drain(5.0)

    rows = A.read_pass("pass-filter", store=store)
    assert rows
    stored = json.dumps(rows)
    assert "a-1" in stored
    assert "canaryfree942" not in stored
    assert "mystery_key" not in stored


def test_recall_writer_calls_the_filter(monkeypatch, tmp_path: Path):
    store = McpTelemetryStore(tmp_path / "audit.db")
    monkeypatch.setattr(
        "menhir.infrastructure.audit_trail.record_lifecycle_event",
        functools.partial(record_lifecycle_event, store=store),
    )
    enabled_before = RECALL.is_enabled()
    RECALL.set_enabled(True)
    try:
        RECALL.audit(
            "gate", "suppress", corr_id="corr-filter",
            details={"mystery_key": "canaryfree942 text here", "candidate_uuid": "c-1"},
        )
    finally:
        RECALL.set_enabled(enabled_before)
    TELEMETRY_WRITER.drain(5.0)

    rows = RECALL.read("corr-filter", store=store)
    assert rows
    stored = json.dumps(rows)
    assert "c-1" in stored
    assert "canaryfree942" not in stored
    assert "mystery_key" not in stored
