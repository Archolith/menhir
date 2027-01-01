"""The delete_memory tool must word each erasure outcome honestly.

Drives ``DeleteMemoryTool.endpoint`` with a fake backend whose ``erase_memory`` returns a canned
outcome, so only the outcome-to-message mapping is under test.
"""

from __future__ import annotations

import asyncio

import pytest

from menhir.mcp.tools.ingest.delete_memory import DeleteMemoryTool
from tests.mcp.error_contract import text_of

pytestmark = [pytest.mark.unit]

# A canonical uuid: delete_memory now refuses any other target as invalid_target before erasing.
NODE = "0b8f6a2e-4c1d-4e7a-9f3b-2d5c8e1a7b40"


class _Backend:
    def __init__(self, outcome: dict) -> None:
        self.outcome = outcome
        self.erased: list[str] = []

    async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict:
        self.erased.append(node_uuid)
        return self.outcome

    async def fetch_memory_by_uuid(self, node_uuid: str, namespace: str | None = None):
        return None


def _run(monkeypatch, outcome: dict) -> str:
    backend = _Backend(outcome)
    monkeypatch.setattr(DeleteMemoryTool, "get_backend", lambda self: backend)
    text = text_of(asyncio.run(DeleteMemoryTool().execute(node_uuid=NODE)))
    assert backend.erased == [NODE]
    return text


def test_prepare_failed_says_did_not_run(monkeypatch):
    text = _run(monkeypatch, {"reason": "prepare_failed", "diagnostics": {"error": "x"}})
    assert "did NOT run" in text
    assert "Erased memory" not in text


def test_erased_incomplete_reports_unknown_provenance_count(monkeypatch):
    text = _run(
        monkeypatch,
        {"reason": "erased_incomplete", "derived": {"unknown_provenance": 2}},
    )
    assert "INCOMPLETE" in text
    assert "2" in text
    assert "completeness could not be confirmed" not in text


def test_erased_incomplete_without_specifics_admits_unconfirmed(monkeypatch):
    text = _run(monkeypatch, {"reason": "erased_incomplete", "derived": {}})
    assert "INCOMPLETE" in text
    assert "completeness could not be confirmed" in text


def test_erased_with_derived_counts_mentions_non_reversible_merges(monkeypatch):
    text = _run(
        monkeypatch,
        {
            "reason": "erased",
            "graph_deleted": 1,
            "purged": {"memory_revisions.old_value": 1},
            "derived": {"entities_deleted": 1, "merge_audits_tombstoned": 3},
        },
    )
    assert text.startswith(f"Erased memory {NODE}")
    assert "3 merge(s) made non-reversible" in text


def test_unknown_reason_never_claims_erasure(monkeypatch):
    text = _run(monkeypatch, {"reason": "weird"})
    assert "Erased memory" not in text
    assert "weird" in text


def test_census_failure_is_named_when_coordinator_reports_unaddressable_known_false(monkeypatch):
    """The coordinator's real key is ``unaddressable_known`` (erasure_coordinator.py, outcome dict).
    Fails if delete_memory reads any other key: the census failure is then reported with the
    generic 'completeness could not be confirmed' text instead of naming the census."""
    text = _run(
        monkeypatch,
        {
            "reason": "erased_incomplete",
            "derived": {},
            "unaddressable": [],
            "unaddressable_rows": {},
            "unaddressable_known": False,
        },
    )
    assert "INCOMPLETE" in text
    assert "census" in text
    assert "completeness could not be confirmed" not in text


def test_census_not_mentioned_when_unaddressable_known_true(monkeypatch):
    """Control for the census test: a successful census must not be reported as failed."""
    text = _run(
        monkeypatch,
        {
            "reason": "erased_incomplete",
            "derived": {},
            "unaddressable": ["telemetry.some_table"],
            "unaddressable_known": True,
        },
    )
    assert "INCOMPLETE" in text
    assert "census" not in text


def test_nothing_to_erase_text_unchanged(monkeypatch):
    text = _run(monkeypatch, {"reason": "nothing_to_erase"})
    assert text == f"No memory found with uuid={NODE}, and no stored content for it."


def _nothing_found(**extra) -> dict:
    return {"reason": "erased_incomplete", "graph_deleted": 0, "purged": {"t.c": 0}, **extra}


def test_incomplete_noop_does_not_claim_an_erase(monkeypatch):
    text = _run(
        monkeypatch,
        _nothing_found(
            derived={"merge_audits_unscrubbed": 1},
            incomplete_reasons=["merge_audits_unscrubbed"],
        ),
    )
    assert (
        f"Nothing was found to erase for {NODE}, but completeness could not be confirmed: "
        "Reasons: merge_audits_unscrubbed."
    ) in text
    assert "Erased memory" not in text
    assert text.count("completeness could not be confirmed") == 1


def test_incomplete_noop_without_details_ends_the_sentence(monkeypatch):
    text = _run(monkeypatch, _nothing_found())
    assert f"Nothing was found to erase for {NODE}, but completeness could not be confirmed." in text
    assert text.count("completeness could not be confirmed") == 1


@pytest.mark.parametrize(
    "changed",
    [
        {"graph_deleted": 1},
        {"purged": {"t.c": 1}},
        {"derived": {"entities_deleted": 1}},
        {"derived": {"entities_flagged": 1}},
        {"derived": {"edges_deleted": 1}},
        {"derived": {"edges_flagged": 1}},
        {"derived": {"conflicts_deleted": 1}},
        {"derived": {"merge_audits_tombstoned": 1}},
        {"derived": {"leftover_views_scrubbed": 1}},
        {"derived": {"leftover_notes_deleted": 1}},
    ],
)
def test_incomplete_erase_that_changed_something_says_erased(monkeypatch, changed):
    text = _run(monkeypatch, {**_nothing_found(), **changed})
    assert f"Erased memory {NODE}, but the erasure is INCOMPLETE:" in text


def test_incomplete_lists_only_the_codes_no_sentence_explains(monkeypatch):
    text = _run(
        monkeypatch,
        {
            "reason": "erased_incomplete",
            "derived": {"twin_missing": True},
            "incomplete_reasons": [
                "observation_drop_failed",
                "twin_missing",
                # A late-twin follow-up merges its codes without its fields.
                "unknown_provenance",
            ],
        },
    )
    assert "no twin link" in text
    assert "Reasons: observation_drop_failed, unknown_provenance." in text
    assert "completeness could not be confirmed" not in text


def test_absent_memory_with_records_cleared_now_says_how_many(monkeypatch):
    text = _run(monkeypatch, {"reason": "graph_already_absent", "purged": {"t.c": 2}})
    assert "2 stored record(s) still held its content. Those are now erased." in text


def test_repeat_delete_does_not_claim_a_new_erase(monkeypatch):
    text = _run(monkeypatch, {"reason": "graph_already_absent", "purged": {"t.c": 0}})
    assert "Nothing was left to erase." in text
    assert "now erased" not in text


@pytest.mark.parametrize(
    "count", ["entities_deleted", "leftover_views_scrubbed", "leftover_notes_deleted"]
)
def test_repeat_delete_that_removed_derived_data_says_so(monkeypatch, count):
    text = _run(monkeypatch, {
        "reason": "graph_already_absent", "purged": {"t.c": 0}, "derived": {count: 1},
    })
    assert "data derived from it was removed or hidden" in text
    assert "Nothing was left to erase" not in text


def test_absent_memory_reports_cleared_records_and_derived_data(monkeypatch):
    text = _run(monkeypatch, {
        "reason": "graph_already_absent", "purged": {"t.c": 2},
        "derived": {"leftover_notes_deleted": 1},
    })
    assert "2 stored record(s) still held its content. Those are now erased." in text
    assert "Data derived from it was also removed or hidden." in text
