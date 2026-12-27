"""Durable final result of an EXPLICIT_ERASURE on its own journal row (Unit 1).

Real journal and real sidecar under ``tmp_path``. No graph is touched here.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import (
    ERASURE_RESULT_BASES,
    ERASURE_RESULT_REASONS,
    ERASED_INCOMPLETE,
    ErasureResult,
    UNKNOWN_BASE_FALLBACK,
    UNRECOGNIZED_REASON,
    decode_erasure_result,
    decode_stored_erasure_result,
    encode_erasure_result,
    read_erasure_result,
)
from menhir.infrastructure.graph_operations_transitions import (
    ESCALATED,
    StaleTransitionError,
)
from menhir.services import (
    erasure_coordinator,
    erasure_resend,
    erasure_result_outcome,
)
from menhir.services.saga_writer_outcomes import (
    COMMITTED_BY_THIS_WRITER,
    commit_or_settle,
)

pytestmark = [pytest.mark.unit]

_TOKEN = "owner-A"
_OTHER = "owner-B"
_SERVICES = Path(__file__).resolve().parents[1] / "src/menhir/services"
_COORDINATOR = _SERVICES / "erasure_coordinator.py"
_SCANNED = (
    (_COORDINATOR, erasure_coordinator),
    (_SERVICES / "erasure_result_outcome.py", erasure_result_outcome),
    (_SERVICES / "erasure_resend.py", erasure_resend),
)


def _prepare(
    journal: GraphOperationsJournal,
    op_id: str = "op",
    *,
    kind: str = "EXPLICIT_ERASURE",
    token: str = _TOKEN,
) -> str:
    if kind == "EXPLICIT_ERASURE":
        request = json.dumps({"targets": []})
        target_key = f"erase|{op_id}"
        extra: dict[str, object] = {}
    else:
        request = json.dumps({"survivor_uuid": "s", "absorbed_uuid": "a"})
        target_key = "s|a"
        extra = {"erasure_watermark": journal.read_erasure_watermark()}
    journal.prepare(
        operation_kind=kind,
        request_json=request,
        target_key=target_key,
        op_id=op_id,
        owner_token=token,
        **extra,
    )
    return op_id


def _sql(journal: GraphOperationsJournal, sql: str, params: tuple[object, ...] = ()) -> None:
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(sql, params)
        conn.commit()


def _committed(journal: GraphOperationsJournal, op_id: str = "op") -> str:
    token = _TOKEN
    _prepare(journal, op_id, token=token)
    journal.mark_committed(
        op_id,
        owner_token=token,
        erasure_result=ErasureResult(
            base="erased", codes=("twin_missing",), resumed=True
        ),
    )
    return token


def _stored(**overrides: object) -> str:
    payload: dict[str, object] = {
        "v": 1,
        "base": "erased",
        "codes": [],
        "resumed": False,
        "token": _TOKEN,
    }
    payload.update(overrides)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------- codec round trip


def test_round_trip_is_canonical_json_and_decodes_back():
    result = ErasureResult(base="graph_already_absent", codes=("foreign_target",), resumed=False)
    raw = encode_erasure_result(result, "tok")

    assert raw == (
        '{"base":"graph_already_absent","codes":["foreign_target"],'
        '"resumed":false,"token":"tok","v":1}'
    )
    assert decode_erasure_result(raw) == result
    stored = decode_stored_erasure_result(raw)
    assert stored is not None and stored.token == "tok" and stored.result == result


def test_unknown_code_and_unknown_base_encode_to_fallbacks():
    unknown_base = encode_erasure_result(
        ErasureResult(base="made_up", codes=("not_a_code", "twin_missing"), resumed=True),
        "tok",
    )
    decoded = decode_stored_erasure_result(unknown_base)
    assert decoded is not None
    assert decoded.result.base == UNKNOWN_BASE_FALLBACK
    assert decoded.result.codes == ("twin_missing", UNRECOGNIZED_REASON)
    assert decoded.result.resumed is True

    unknown_code = decode_erasure_result(
        encode_erasure_result(ErasureResult(base="erased", codes=("not_a_code",)), "tok")
    )
    assert unknown_code == ErasureResult(
        base="erased", codes=(UNRECOGNIZED_REASON,), resumed=False
    )
    assert "erased_incomplete" not in ERASURE_RESULT_BASES


def test_decoder_rejects_unknown_stored_base_or_code():
    assert decode_erasure_result(_stored(base=ERASED_INCOMPLETE)) is None
    assert decode_erasure_result(_stored(base="made_up")) is None
    assert decode_erasure_result(_stored(codes=["not_a_code"])) is None
    assert decode_erasure_result(_stored(codes=["twin_missing"])) is not None


# --------------------------------------------------------------- damaged column


DAMAGED = {
    "bad_json": "{not json",
    "empty": "",
    "wrong_version": _stored(v=2),
    "v_true": _stored(v=True),
    "codes_not_list": _stored(codes="twin_missing"),
    "unhashable_code": _stored(codes=[["twin_missing"]]),
    "non_bool_resumed": _stored(resumed=1),
    "empty_token": _stored(token=""),
    "int_token": _stored(token=7),
    "unknown_code": _stored(codes=["not_a_code"]),
    "unknown_base": _stored(base="made_up"),
    "erased_incomplete_base": _stored(base=ERASED_INCOMPLETE),
    "too_deep": "[" * 100_000,
}


@pytest.mark.parametrize("raw", list(DAMAGED.values()), ids=list(DAMAGED))
def test_damaged_or_unknown_stored_json_reads_none_and_never_raises(tmp_path, raw):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    _sql(
        journal,
        "UPDATE graph_operations SET state = 'COMMITTED', resolved_by_token = ?, "
        "erasure_result = ? WHERE op_id = 'op'",
        (_TOKEN, raw),
    )

    assert decode_erasure_result(raw) is None
    row = journal.get("op")
    assert row is not None and row["state"] == "COMMITTED"
    assert read_erasure_result(row) is None
    assert read_erasure_result({**row, "erasure_result": None}) is None


def test_bad_utf8_column_reads_none_and_journal_queries_still_work(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "bad")
    _prepare(journal, "good")
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_result = CAST(? AS TEXT) WHERE op_id = 'bad'",
            (b"\xff\xfe{",),
        )
        assert conn.execute(
            "SELECT typeof(erasure_result) FROM graph_operations WHERE op_id = 'bad'"
        ).fetchone()[0] == "text"
        conn.commit()

    bad = journal.get("bad")
    assert bad is not None and bad["state"] == "PREPARED"
    assert bad["erasure_result"] is None
    assert read_erasure_result(bad) is None

    by_iter = {r["op_id"]: r for r in journal.iter_by_state("PREPARED")}
    by_list = {r["op_id"]: r for r in journal.list_by_state("PREPARED")}
    assert set(by_iter) == set(by_list) == {"bad", "good"}
    assert by_iter["bad"]["erasure_result"] is None
    assert by_list["bad"]["erasure_result"] is None
    assert decode_erasure_result(b"\xff\xfe{") is None


def test_old_database_without_the_column_is_upgraded_and_old_rows_read_none(tmp_path):
    db = tmp_path / "old.db"
    journal = GraphOperationsJournal(db_path=db)
    _prepare(journal, "old")
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE graph_operations DROP COLUMN erasure_result")
        conn.execute(
            "UPDATE graph_operations SET state = 'COMMITTED', resolved_by_token = 'old-claim' "
            "WHERE op_id = 'old'"
        )
        conn.commit()

    upgraded = GraphOperationsJournal(db_path=db)
    row = upgraded.get("old")
    assert row is not None
    assert "erasure_result" in row and row["erasure_result"] is None
    assert read_erasure_result(row) is None
    assert upgraded.amend_erasure_result("old", add=["twin_missing"]) is False


# --------------------------------------------------------------- commit writes together


def test_commit_writes_state_and_result_together(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    result = ErasureResult(
        base="erased", codes=("twin_missing", "saved_queries_unchecked"), resumed=True
    )

    journal.mark_committed("op", owner_token=_TOKEN, erasure_result=result)

    row = journal.get("op")
    assert row["state"] == "COMMITTED" and row["resolved_by_token"] == _TOKEN
    assert row["erasure_result"] == encode_erasure_result(result, _TOKEN)
    assert read_erasure_result(row) == {
        "reason": ERASED_INCOMPLETE,
        "incomplete_reasons": ["saved_queries_unchecked", "twin_missing"],
        "resumed": True,
    }
    _sql(journal, "UPDATE graph_operations SET state = 'NEEDS_REVIEW' WHERE op_id = 'op'")
    assert read_erasure_result(journal.get("op")) is None


def test_the_result_is_written_in_the_update_that_commits(tmp_path):
    """A row is never COMMITTED without its result, not even between two statements."""
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    _sql(
        journal,
        "CREATE TRIGGER no_bare_commit BEFORE UPDATE ON graph_operations "
        "WHEN NEW.state = 'COMMITTED' AND NEW.erasure_result IS NULL "
        "BEGIN SELECT RAISE(ABORT, 'committed without its result'); END",
    )

    journal.mark_committed(
        "op", owner_token=_TOKEN, erasure_result=ErasureResult(base="erased")
    )

    assert read_erasure_result(journal.get("op"))["reason"] == "erased"


def test_commit_without_codes_reports_the_base(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    journal.mark_committed(
        "op", owner_token=_TOKEN, erasure_result=ErasureResult(base="nothing_to_erase")
    )

    assert read_erasure_result(journal.get("op")) == {
        "reason": "nothing_to_erase",
        "incomplete_reasons": [],
        "resumed": False,
    }


def test_commit_without_result_leaves_the_sql_as_today(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")

    journal.mark_committed("op", owner_token=_TOKEN)

    row = journal.get("op")
    assert row["state"] == "COMMITTED" and row["erasure_result"] is None
    assert read_erasure_result(row) is None


def test_refused_commit_writes_nothing(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    result = ErasureResult(base="erased", codes=("twin_missing",))

    with pytest.raises(StaleTransitionError):
        journal.mark_committed("op", owner_token=_OTHER, erasure_result=result)

    row = journal.get("op")
    assert row["state"] == "PREPARED" and row["erasure_result"] is None
    assert read_erasure_result(row) is None


# --------------------------------------------------------------- token trust and escalation


def test_escalated_row_reads_none_and_old_operator_close_still_reads_none(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    journal.mark_committed(
        "op", owner_token=_TOKEN, erasure_result=ErasureResult(base="erased")
    )
    raw = journal.get("op")["erasure_result"]

    assert journal.escalate_after_refused_commit(
        "op", owner_token=_TOKEN, observed_error="late graph work"
    ) == ESCALATED
    escalated = journal.get("op")
    assert escalated["state"] == "NEEDS_REVIEW"
    assert escalated["erasure_result"] == raw
    assert read_erasure_result(escalated) is None

    # An older build's operator close ignores the column and stamps its own token.
    _sql(
        journal,
        "UPDATE graph_operations SET state = 'COMMITTED', resolved_by_token = 'operator:alice' "
        "WHERE op_id = 'op'",
    )
    closed = journal.get("op")
    assert closed["erasure_result"] == raw
    assert read_erasure_result(closed) is None


def test_reopened_row_committed_by_another_token_without_result_reads_none(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "op")
    journal.mark_committed(
        "op", owner_token=_TOKEN, erasure_result=ErasureResult(base="erased")
    )
    journal.escalate_after_refused_commit(
        "op", owner_token=_TOKEN, observed_error="late graph work"
    )
    assert journal.reopen_quarantined_erasure(
        "op", owner_token=_OTHER, operator="alice"
    ) is True

    journal.mark_committed("op", owner_token=_OTHER)

    row = journal.get("op")
    assert row["state"] == "COMMITTED" and row["resolved_by_token"] == _OTHER
    assert row["erasure_result"] is not None  # not cleared; the old token is what hides it
    assert read_erasure_result(row) is None


def test_read_trusts_only_the_explicit_erasure_kind_and_committed_state(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _committed(journal, "op")
    row = journal.get("op")
    assert read_erasure_result(row) is not None
    assert read_erasure_result({**row, "operation_kind": "ENTITY_MERGE"}) is None
    assert read_erasure_result({**row, "resolved_by_token": _OTHER}) is None
    assert read_erasure_result({**row, "resolved_by_token": ""}) is None
    assert read_erasure_result({**row, "resolved_by_token": None}) is None


# --------------------------------------------------------------- amend


def test_amend_add_remove_keeps_base_resumed_token_and_row_stamps(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    token = _committed(journal, "op")
    before = journal.get("op")

    assert journal.amend_erasure_result(
        "op", add=["late_twin_erase_failed", "not_a_code", "twin_missing"]
    ) is True
    after = journal.get("op")
    assert after["state"] == before["state"]
    assert after["resolved_by_token"] == before["resolved_by_token"]
    assert after["committed_at"] == before["committed_at"]
    stored = decode_stored_erasure_result(after["erasure_result"])
    assert stored is not None
    assert stored.token == token
    assert stored.result.base == "erased" and stored.result.resumed is True
    assert stored.result.codes == (
        "late_twin_erase_failed",
        "twin_missing",
        UNRECOGNIZED_REASON,
    )
    assert read_erasure_result(after)["reason"] == ERASED_INCOMPLETE

    assert journal.amend_erasure_result(
        "op", remove=["late_twin_erase_failed", "not_present"], add=["foreign_target"]
    ) is True
    final = decode_erasure_result(journal.get("op")["erasure_result"])
    assert final is not None
    assert final.codes == (
        "foreign_target",
        "twin_missing",
        UNRECOGNIZED_REASON,
    )

    # remove runs before add: the same code in both ends up present.
    assert journal.amend_erasure_result(
        "op", remove=["foreign_target"], add=["foreign_target"]
    ) is True
    again = decode_erasure_result(journal.get("op")["erasure_result"])
    assert again is not None and "foreign_target" in again.codes


def test_amend_refuses_when_the_row_is_missing_or_not_trusted(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    assert journal.amend_erasure_result("missing", add=["twin_missing"]) is False

    _prepare(journal, "prepared")
    assert journal.amend_erasure_result("prepared", add=["twin_missing"]) is False
    assert journal.get("prepared")["erasure_result"] is None

    token = _committed(journal, "committed")
    raw = journal.get("committed")["erasure_result"]
    _sql(
        journal,
        "UPDATE graph_operations SET resolved_by_token = ? WHERE op_id = 'committed'",
        (_OTHER,),
    )
    assert journal.amend_erasure_result("committed", add=["twin_missing"]) is False
    assert journal.get("committed")["erasure_result"] == raw

    _sql(
        journal,
        "UPDATE graph_operations SET resolved_by_token = ? WHERE op_id = 'committed'",
        (token,),
    )
    _sql(
        journal,
        "UPDATE graph_operations SET erasure_result = '{not json' WHERE op_id = 'committed'",
    )
    assert journal.amend_erasure_result("committed", add=["twin_missing"]) is False
    assert journal.get("committed")["erasure_result"] == "{not json"

    _sql(
        journal,
        "UPDATE graph_operations SET state = 'NEEDS_REVIEW' WHERE op_id = 'committed'",
    )
    assert journal.amend_erasure_result("committed", add=["twin_missing"]) is False


# --------------------------------------------------------------- other saga kinds


def test_another_saga_kind_never_gets_a_result(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    _prepare(journal, "merge", kind="ENTITY_MERGE")

    journal.mark_committed(
        "merge",
        owner_token=_TOKEN,
        erasure_result=ErasureResult(base="erased", codes=("twin_missing",)),
    )

    row = journal.get("merge")
    assert row["state"] == "COMMITTED"
    assert row["erasure_result"] is None
    assert read_erasure_result(row) is None


# --------------------------------------------------------------- commit_or_settle


def test_commit_or_settle_without_result_calls_todays_signature_double():
    calls: list[tuple[str, str, bool]] = []

    class LegacyDouble:
        def mark_committed(
            self, op_id: str, *, owner_token: str, after_graph_work: bool
        ) -> None:
            calls.append((op_id, owner_token, after_graph_work))

    outcome = commit_or_settle(
        LegacyDouble(),
        "op",
        owner_token="tok",
        after_graph_work=True,
        observed="done",
    )

    assert outcome == COMMITTED_BY_THIS_WRITER
    assert calls == [("op", "tok", True)]


def test_commit_or_settle_passes_a_given_result_through():
    seen: dict[str, object] = {}

    class ResultDouble:
        def mark_committed(
            self,
            op_id: str,
            *,
            owner_token: str,
            after_graph_work: bool,
            erasure_result: ErasureResult | None = None,
        ) -> None:
            seen.update(
                op_id=op_id,
                owner_token=owner_token,
                after_graph_work=after_graph_work,
                erasure_result=erasure_result,
            )

    result = ErasureResult(base="erased", codes=("twin_missing",))
    outcome = commit_or_settle(
        ResultDouble(),
        "op",
        owner_token="tok",
        after_graph_work=False,
        observed="done",
        erasure_result=result,
    )

    assert outcome == COMMITTED_BY_THIS_WRITER
    assert seen["erasure_result"] == result


# --------------------------------------------------------------- closed set from source


_REASON_VARS = frozenset({"incomplete_reasons", "recorded_reasons", "seeded_reasons", "reasons"})
_REASON_FUNCTIONS = frozenset(
    {
        "_verification_reasons",
        "_derived_reason_codes",
        "_verify_purged_row",
        "_note_restored_inventory",
        "verification_reasons",
        "derived_reason_codes",
        "finish_erasure_outcome",
        "late_twin_outcome",
        "erase_late_twin",
        "_late_twin_unknown",
        "mark_late_twin_pending",
        "record_late_twin_follow_up",
    }
)


def _constant_text(node: ast.AST, module: object) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id.isupper():
        value = getattr(module, node.id, None)
        if isinstance(value, str):
            return value
    return None


def _list_codes(node: ast.AST, module: object) -> set[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, (ast.List, ast.Tuple, ast.Set)):
            for element in child.elts:
                text = _constant_text(element, module)
                if text is not None:
                    found.add(text)
    return found


def _target_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return {name for element in target.elts for name in _target_names(element)}
    return set()


def _module_incomplete_codes(path: Path, module: object) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    codes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            target = node.func.value
            name = target.id if isinstance(target, ast.Name) else ""
            if name in _REASON_VARS and node.func.attr in {"append", "extend"}:
                for arg in node.args:
                    if node.func.attr == "append":
                        text = _constant_text(arg, module)
                        if text is not None:
                            codes.add(text)
                    else:
                        codes |= _list_codes(arg, module)
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "incomplete_reasons":
                    codes |= _list_codes(value, module)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if _target_names(target) & _REASON_VARS:
                    codes |= _list_codes(node.value, module)
                if isinstance(target, ast.Subscript):
                    index = target.slice
                    if isinstance(index, ast.Constant) and index.value in _REASON_VARS:
                        codes |= _list_codes(node.value, module)
        if isinstance(node, ast.FunctionDef) and node.name in _REASON_FUNCTIONS:
            codes |= _list_codes(node, module)
    return codes


def _emitted_incomplete_codes() -> set[str]:
    codes: set[str] = set()
    for path, module in _SCANNED:
        codes |= _module_incomplete_codes(path, module)
    return codes


def test_every_coordinator_reason_code_is_in_the_closed_set():
    emitted = _emitted_incomplete_codes()

    assert {"foreign_target", "late_twin_erase_failed", "saved_queries_unchecked"} <= emitted
    assert emitted <= ERASURE_RESULT_REASONS
    assert UNRECOGNIZED_REASON in ERASURE_RESULT_REASONS
    assert UNKNOWN_BASE_FALLBACK in ERASURE_RESULT_BASES
