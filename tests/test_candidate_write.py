"""Offline tests for the candidate-approval write path.

Two units, both pure/offline (no graph, no I/O):

* ``menhir.domain.candidate_write.build_candidate_write`` - the evidence text and spans, the
  deterministic turn identity, the per-row ``TypedAssertion`` values and the tier/cap guards.
* ``menhir.infrastructure.candidate_write_repository.write_approved_candidate`` - the ONE fenced
  statement: the fence refusal, the single ``tx.execute`` call, the approval-token/binding guard
  and the flip, and the written/not_written results.

Every rule has a test that fails if it is removed.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.candidate_write import (
    EVIDENCE_TEXT_CAP,
    CandidateWrite,
    build_candidate_write,
)
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure import candidate_write_repository as repo_module
from menhir.infrastructure.candidate_write_repository import write_approved_candidate
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.typed_assertion_repair_repository import TypedAssertionRepairMixin

pytestmark = pytest.mark.unit

CANDIDATE_UUID = "cand-1"
SUBJECT_UUID = "ent-1"
FALLBACK_VALID_AT = "2026-01-01T00:00:00+00:00"
LEARNED_AT = "2026-01-02T00:00:00+00:00"


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "attribute": "age",
        "value_kind": "count",
        "value": 40,
        "quote": "he is 40",
    }
    row.update(overrides)
    return row


def _structured(rows: list[dict[str, Any]]):
    return parse_structured_candidate({"entity_uuid": SUBJECT_UUID, "rows": rows})


def _build(
    rows: list[dict[str, Any]] | None = None,
    *,
    candidate_uuid: str = CANDIDATE_UUID,
    tier: str = "user",
    namespace: str | None = "tenant-a",
) -> CandidateWrite:
    return build_candidate_write(
        candidate_uuid=candidate_uuid,
        namespace=namespace,
        structured=_structured(rows if rows is not None else [_row()]),
        subject_uuid=SUBJECT_UUID,
        subject_display="Alice",
        tier=tier,
        fallback_valid_at=FALLBACK_VALID_AT,
        learned_at=LEARNED_AT,
    )


# --------------------------------------------------------------------------- builder: evidence
def test_evidence_text_dedupes_quotes_in_first_seen_order() -> None:
    write = _build(
        [
            _row(attribute="age", quote="he is 40"),
            _row(attribute="height", value_kind="measurement", value=180.0, quote="he is tall"),
            _row(attribute="weight", value_kind="measurement", value=80.0, quote="he is 40"),
        ]
    )
    assert write.evidence_text == "he is 40\nhe is tall"


def test_each_row_span_points_at_the_first_occurrence_of_its_quote() -> None:
    write = _build(
        [
            _row(attribute="age", quote="he is 40"),
            _row(attribute="height", value_kind="measurement", value=180.0, quote="he is tall"),
            _row(attribute="weight", value_kind="measurement", value=80.0, quote="he is 40"),
        ]
    )
    text = write.evidence_text
    for assertion in write.rows:
        assert text[assertion.span_start : assertion.span_end] == assertion.stated_span
    # The repeated quote keeps the FIRST offset, not a later one.
    assert write.rows[0].span_start == write.rows[2].span_start == 0
    assert write.rows[0].span_end == write.rows[2].span_end == len("he is 40")
    assert write.rows[1].span_start == len("he is 40") + 1

def _long_quote_rows(total: int) -> list[dict[str, Any]]:
    """Rows whose distinct quotes join to exactly ``total`` characters.

    Each quote is capped at 1000 characters by the structured-candidate parser, so the joined
    evidence text is built from several rows. The last quote takes whatever budget is left.
    """
    rows: list[dict[str, Any]] = []
    remaining = total
    index = 0
    while remaining > 0:
        take = min(1000, remaining)
        rows.append(
            _row(
                attribute=f"attr-{index}",
                value_kind="measurement",
                value=float(index + 1),
                quote=chr(ord("a") + index) * take,
            )
        )
        remaining -= take + 1  # + the "\n" separator
        index += 1
    return rows

def test_evidence_text_over_the_cap_is_rejected() -> None:
    with pytest.raises(ValueError, match="evidence too long"):
        _build(_long_quote_rows(EVIDENCE_TEXT_CAP + 1))


def test_evidence_text_at_the_cap_is_accepted() -> None:
    write = _build(_long_quote_rows(EVIDENCE_TEXT_CAP))
    assert len(write.evidence_text) == EVIDENCE_TEXT_CAP
# --------------------------------------------------------------------------- builder: identity
def test_turn_id_is_deterministic_and_stable_across_calls() -> None:
    first = _build()
    second = _build()
    assert first.turn_id == second.turn_id
    assert first.turn_key == second.turn_key == "cand:" + CANDIDATE_UUID


def test_turn_id_differs_per_candidate() -> None:
    assert _build(candidate_uuid="cand-1").turn_id != _build(candidate_uuid="cand-2").turn_id


def test_turn_id_is_the_episode_uuid_of_every_row() -> None:
    write = _build([_row(), _row(attribute="height", value_kind="measurement", value=180.0)])
    assert {assertion.episode_uuid for assertion in write.rows} == {write.turn_id}


# --------------------------------------------------------------------------- builder: tier
@pytest.mark.parametrize("tier", ["user", "agent"])
def test_supported_tiers_are_accepted(tier: str) -> None:
    write = _build(tier=tier)
    assert write.tier == tier
    assert write.rows[0].evidence_tier == tier


@pytest.mark.parametrize("tier", ["trusted_tool", "manual", "", "USER"])
def test_unsupported_tier_is_rejected(tier: str) -> None:
    with pytest.raises(ValueError, match="tier must be one of"):
        _build(tier=tier)


# --------------------------------------------------------------------------- builder: time
def test_blank_row_at_falls_back_to_fallback_valid_at() -> None:
    write = _build([_row(at="")])
    assertion = write.rows[0]
    assert assertion.valid_at == FALLBACK_VALID_AT
    assert assertion.time_basis == "learned_fallback"
    assert assertion.learned_at == LEARNED_AT


def test_stated_row_at_is_used_with_explicit_time_basis() -> None:
    write = _build([_row(at="2026-03-04")])
    assertion = write.rows[0]
    assert assertion.valid_at == "2026-03-04T00:00:00+00:00"
    assert assertion.time_basis == "explicit"


def test_time_basis_differs_between_stated_and_blank_rows() -> None:
    write = _build(
        [
            _row(attribute="age", at="2026-03-04"),
            _row(attribute="height", value_kind="measurement", value=180.0, at=""),
        ]
    )
    assert write.rows[0].time_basis == "explicit"
    assert write.rows[1].time_basis == "learned_fallback"
    assert write.rows[0].valid_at != write.rows[1].valid_at


# --------------------------------------------------------------------------- builder: rows
def test_claim_ordinal_is_the_row_index() -> None:
    write = _build(
        [
            _row(attribute="age", quote="he is 40"),
            _row(attribute="height", value_kind="measurement", value=180.0, quote="he is tall"),
            _row(attribute="weight", value_kind="measurement", value=80.0, quote="he is heavy"),
        ]
    )
    assert [assertion.claim_ordinal for assertion in write.rows] == [0, 1, 2]


def test_metadata_carries_candidate_uuid_and_row_index() -> None:
    write = _build(
        [
            _row(attribute="age", quote="he is 40"),
            _row(attribute="height", value_kind="measurement", value=180.0, quote="he is tall"),
        ]
    )
    assert write.rows[0].metadata == {"candidate_uuid": CANDIDATE_UUID, "candidate_row": 0}
    assert write.rows[1].metadata == {"candidate_uuid": CANDIDATE_UUID, "candidate_row": 1}


def test_rows_carry_the_subject_and_namespace() -> None:
    write = _build()
    assertion = write.rows[0]
    assert assertion.subject_uuid == SUBJECT_UUID
    assert assertion.subject_display == "Alice"
    assert assertion.namespace == "tenant-a"
    assert assertion.stated_span == "he is 40"


# --------------------------------------------------------------------------- repository: fenced
class _FakeTx:
    """A transaction that records every ``execute`` call and returns canned rows."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows if rows is not None else []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return self.rows


def _patch_fence(monkeypatch: pytest.MonkeyPatch, tx: _FakeTx) -> dict[str, Any]:
    """Replace ``execute_copy_fenced`` in the repository module with a fake that runs ``work``."""
    captured: dict[str, Any] = {}

    def fake_fence(neo4j: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return kwargs["work"](tx)

    monkeypatch.setattr(repo_module, "execute_copy_fenced", fake_fence)
    return captured


def _write(monkeypatch: pytest.MonkeyPatch, tx: _FakeTx, **overrides: Any) -> dict[str, Any]:
    _patch_fence(monkeypatch, tx)
    kwargs: dict[str, Any] = {
        "candidate_uuid": CANDIDATE_UUID,
        "approval_token": "tok-1",
        "namespace": "tenant-a",
        "subject_uuid": SUBJECT_UUID,
        "write": _build(),
        "read_epoch": 3,
    }
    kwargs.update(overrides)
    return write_approved_candidate(object(), **kwargs)


def test_copy_fenced_returns_fenced_with_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_fence(neo4j: Any, **kwargs: Any) -> Any:
        raise CopyFenced("epoch_moved")

    monkeypatch.setattr(repo_module, "execute_copy_fenced", fake_fence)
    result = write_approved_candidate(
        object(),
        candidate_uuid=CANDIDATE_UUID,
        approval_token="tok-1",
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        write=_build(),
        read_epoch=3,
    )
    assert result == {"status": "fenced", "reason": "epoch_moved"}


def test_work_runs_exactly_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _write(monkeypatch, tx)
    assert len(tx.calls) == 1


def test_statement_guards_on_the_approval_token_and_binding_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _write(monkeypatch, tx)
    query, params = tx.calls[0]
    assert "c.approval_token = $approval_token" in query
    assert "c.approval_state = 'binding'" in query
    assert params["approval_token"] == "tok-1"
    assert params["candidate_uuid"] == CANDIDATE_UUID


def test_neo4j_statement_locks_the_candidate_then_rechecks_the_binding_under_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if Neo4j checks the binding state, token, subject and epoch without the lock."""
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _write(monkeypatch, tx)
    query, params = tx.calls[0]
    lock = query.index("SET c._candidate_review_lock = true")
    recheck = query.index("c.approval_state = 'binding'")
    assert lock < recheck
    assert "c.approval_subject_uuid = $subject_uuid" in query
    assert "c.approval_erasure_epoch = $read_epoch" in query
    assert params["read_epoch"] == 3


def test_falkor_statement_has_the_same_checks_without_the_lock() -> None:
    """Fails if Falkor grafts the Neo4j lock or drops a binding check from the candidate WHERE."""
    from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J

    falkor = repo_module._candidate_guard(FALKOR)
    assert "_candidate_review_lock" not in falkor
    for check in (
        "c.approval_state = 'binding'",
        "c.approval_token = $approval_token",
        "c.approval_subject_uuid = $subject_uuid",
        "c.approval_erasure_epoch = $read_epoch",
    ):
        assert check in falkor
        assert check in repo_module._candidate_guard(NEO4J)


def test_statement_no_longer_sets_the_approval_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the write sets approval_subject_uuid again (the claim owns it)."""
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _write(monkeypatch, tx)
    assert "SET c.approval_subject_uuid" not in tx.calls[0][0]
    assert "c.approval_subject_uuid = $subject_uuid,\n" not in tx.calls[0][0]


def test_statement_flips_the_candidate_to_done(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _write(monkeypatch, tx)
    query, _params = tx.calls[0]
    assert "c.approval_state = 'done'" in query
    assert "c.scope = 'PERSISTENT'" not in query


def test_written_result_carries_the_assertion_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = _FakeTx(rows=[{"ids": ["a-1", "a-2"]}])
    result = _write(monkeypatch, tx)
    assert result == {"status": "written", "assertion_ids": ["a-1", "a-2"]}


def test_no_rows_returns_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = _FakeTx(rows=[])
    result = _write(monkeypatch, tx)
    assert result == {"status": "not_written"}


def test_fence_is_called_with_the_namespace_epoch_and_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    write = _build()
    captured = _patch_fence(monkeypatch, tx)
    write_approved_candidate(
        object(),
        candidate_uuid=CANDIDATE_UUID,
        approval_token="tok-1",
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        write=write,
        read_epoch=3,
    )
    assert captured["namespace_key"] == "tenant-a"
    assert captured["read_epoch"] == 3
    assert captured["source_uuids"] == [CANDIDATE_UUID, write.turn_id]
    assert captured["anchor_uuids"] == [SUBJECT_UUID]


def test_row_without_ids_is_written_with_no_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = _FakeTx(rows=[{"ids": []}])
    result = _write(monkeypatch, tx)
    assert result == {"status": "written", "assertion_ids": []}


# --------------------------------------------------------------------------- repository: params
def test_row_params_come_from_the_shared_param_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = _build(
        [
            _row(attribute="age", quote="he is 40"),
            _row(attribute="height", value_kind="measurement", value=180.0, quote="he is tall"),
        ]
    )
    seen: list[Any] = []
    original = TypedAssertionRepairMixin._to_params

    def spy(assertion: Any) -> dict[str, Any]:
        seen.append(assertion)
        return original(assertion)

    monkeypatch.setattr(TypedAssertionRepairMixin, "_to_params", staticmethod(spy))
    tx = _FakeTx(rows=[{"ids": ["a-1"]}])
    _patch_fence(monkeypatch, tx)
    write_approved_candidate(
        object(),
        candidate_uuid=CANDIDATE_UUID,
        approval_token="tok-1",
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        write=write,
        read_epoch=3,
    )
    assert seen == list(write.rows)
    _query, params = tx.calls[0]
    assert len(params["rows"]) == len(write.rows)
    assert params["rows"][0]["claim_ordinal"] == 0
    assert params["rows"][1]["claim_ordinal"] == 1


@pytest.mark.parametrize("native", [False, True])
def test_row_instants_are_encoded_only_for_a_native_engine(native: bool) -> None:
    from types import SimpleNamespace

    from menhir.infrastructure.candidate_write_repository import _row_params
    from menhir.infrastructure.falkor_instant import encode_instant

    write = _build([_row(at="2026-03-04T10:00:00+02:00")])
    row = _row_params(write, SimpleNamespace(native=native))[0]  # type: ignore[arg-type]

    plain = write.rows[0].valid_at
    assert plain == "2026-03-04T08:00:00+00:00"
    assert row["valid_at"] == (encode_instant(plain) if native else plain)
