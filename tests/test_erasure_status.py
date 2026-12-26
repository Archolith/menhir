"""Pure description of one EXPLICIT_ERASURE journal row, bounded by namespace visibility.

Most rows are plain dicts. The undecodable-bytes case uses a real :class:`GraphOperationsJournal`
on a ``tmp_path`` SQLite file so it reads through the journal's lenient text path.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import (
    ErasureResult,
    encode_erasure_result,
)
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.services.erasure_status import (
    NEXT_STEP_FINISHED,
    NEXT_STEP_FINISHED_INCOMPLETE,
    NEXT_STEP_FINISHED_UNRECORDED,
    NEXT_STEP_NEEDS_OPERATOR,
    NEXT_STEP_NOT_STARTED,
    NEXT_STEP_UNFINISHED,
    NEXT_STEP_UNKNOWN,
    describe_erase_status,
)

pytestmark = [pytest.mark.unit]

_TOKEN = "owner-token"
_COMMITTED_AT = "2026-02-01T00:00:00+00:00"
_RETRY_AT = "2026-03-01T00:00:00+00:00"
_REPLY_KEYS = {
    "op_id",
    "target",
    "status",
    "result",
    "result_recorded",
    "started_at",
    "finished_at",
    "next_retry_at",
    "next_step",
}


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "op_id": "op-1",
        "operation_kind": "EXPLICIT_ERASURE",
        "state": "PREPARED",
        "target_key": None,
        "target_uuid": "m-1",
        "request_json": json.dumps({"targets": ["m-1"]}),
        "created_at": "2026-01-01T00:00:00+00:00",
        "committed_at": None,
        "erasure_next_retry_at": None,
        "erasure_result": None,
        "resolved_by_token": None,
        "last_error": None,
        "owner_token": _TOKEN,
    }
    row.update(overrides)
    return row


def _request(**fields: object) -> str:
    return json.dumps({"targets": ["m-1"], **fields})


@pytest.mark.parametrize(
    ("state", "status", "next_step", "finished_at", "next_retry_at"),
    [
        ("COMMITTED", "finished", NEXT_STEP_FINISHED_UNRECORDED, _COMMITTED_AT, None),
        (
            "PREPARED",
            "unfinished",
            NEXT_STEP_UNFINISHED.replace("{op_id}", "op-1"),
            None,
            _RETRY_AT,
        ),
        (
            "NEEDS_REVIEW",
            "needs_operator",
            NEXT_STEP_NEEDS_OPERATOR.replace("{op_id}", "op-1"),
            None,
            None,
        ),
        ("FAILED", "not_started", NEXT_STEP_NOT_STARTED, None, None),
        (
            "REVERSED",
            "unknown",
            NEXT_STEP_UNKNOWN.replace("{op_id}", "op-1"),
            None,
            None,
        ),
        (
            "NOT_A_STATE",
            "unknown",
            NEXT_STEP_UNKNOWN.replace("{op_id}", "op-1"),
            None,
            None,
        ),
    ],
    ids=["committed", "prepared", "needs_review", "failed", "reversed", "other"],
)
def test_every_state_maps_to_its_status_step_and_times(
    state, status, next_step, finished_at, next_retry_at
):
    row = _row(state=state, committed_at=_COMMITTED_AT, erasure_next_retry_at=_RETRY_AT)

    reply = describe_erase_status(row, namespace=None)

    assert reply is not None
    assert set(reply) == _REPLY_KEYS
    assert reply["status"] == status
    assert reply["next_step"] == next_step
    assert reply["started_at"] == row["created_at"]
    assert reply["finished_at"] == finished_at
    assert reply["next_retry_at"] == next_retry_at


def test_non_string_times_read_as_none():
    prepared = _row(
        state="PREPARED",
        created_at=123,
        committed_at=456,
        erasure_next_retry_at=789,
    )
    reply = describe_erase_status(prepared, namespace=None)
    assert reply is not None
    assert reply["started_at"] is None
    assert reply["finished_at"] is None
    assert reply["next_retry_at"] is None

    committed = _row(state="COMMITTED", created_at=123, committed_at=456)
    reply = describe_erase_status(committed, namespace=None)
    assert reply is not None
    assert reply["started_at"] is None
    assert reply["finished_at"] is None


@pytest.mark.parametrize(
    "stored",
    [None, "{not json", '{"v": 1}', "[]"],
    ids=["missing", "bad_json", "incomplete_object", "not_object"],
)
def test_committed_without_a_trusted_result_shows_no_result(stored):
    row = _row(
        state="COMMITTED",
        committed_at=_COMMITTED_AT,
        resolved_by_token=_TOKEN,
        erasure_result=stored,
    )

    reply = describe_erase_status(row, namespace=None)

    assert reply is not None
    assert reply["status"] == "finished"
    assert reply["result"] is None
    assert reply["result_recorded"] is False
    assert reply["next_step"] == NEXT_STEP_FINISHED_UNRECORDED


def test_committed_result_written_by_another_token_is_not_trusted():
    row = _row(
        state="COMMITTED",
        committed_at=_COMMITTED_AT,
        resolved_by_token=_TOKEN,
        erasure_result=encode_erasure_result(ErasureResult(base="erased"), "other-token"),
    )

    reply = describe_erase_status(row, namespace=None)

    assert reply is not None
    assert reply["result"] is None
    assert reply["result_recorded"] is False
    assert reply["next_step"] == NEXT_STEP_FINISHED_UNRECORDED


@pytest.mark.parametrize(
    ("codes", "expected_result", "expected_step"),
    [
        (
            (),
            {"reason": "erased", "incomplete_reasons": [], "resumed": False},
            NEXT_STEP_FINISHED,
        ),
        (
            ("twin_missing",),
            {
                "reason": "erased_incomplete",
                "incomplete_reasons": ["twin_missing"],
                "resumed": False,
            },
            NEXT_STEP_FINISHED_INCOMPLETE,
        ),
    ],
    ids=["complete", "incomplete"],
)
def test_committed_trusted_result_is_returned(codes, expected_result, expected_step):
    row = _row(
        state="COMMITTED",
        committed_at=_COMMITTED_AT,
        resolved_by_token=_TOKEN,
        erasure_result=encode_erasure_result(
            ErasureResult(base="erased", codes=codes), _TOKEN
        ),
    )

    reply = describe_erase_status(row, namespace=None)

    assert reply is not None
    assert reply["result"] == expected_result
    assert reply["result_recorded"] is True
    assert reply["next_step"] == expected_step


def test_memory_erase_is_visible_via_caller_namespace():
    row = _row(request_json=_request(caller_namespace="team-a"))

    reply = describe_erase_status(row, namespace="team-a")

    assert reply is not None
    assert reply["target"] == "memory"
    assert set(reply) == _REPLY_KEYS


@pytest.mark.parametrize(
    "caller",
    [{}, {"caller_namespace": None}, {"caller_namespace": ""}],
    ids=["missing", "none", "empty"],
)
def test_memory_erase_is_visible_via_namespace_keys(caller):
    row = _row(request_json=_request(namespace_keys=["team-a"], **caller))

    reply = describe_erase_status(row, namespace="team-a")

    assert reply is not None
    assert reply["target"] == "memory"


def test_memory_erase_with_mixed_namespace_keys_is_not_visible():
    row = _row(request_json=_request(namespace_keys=["team-a", "team-b"]))

    assert describe_erase_status(row, namespace="team-a") is None
    assert describe_erase_status(row, namespace="team-b") is None


@pytest.mark.parametrize(
    "fields",
    [{}, {"namespace_keys": []}, {"namespace_keys": None}, {"caller_namespace": ""}],
    ids=["missing", "empty", "none", "empty_caller"],
)
@pytest.mark.parametrize("limit", ["default", "team-a"])
def test_memory_erase_without_usable_keys_is_not_visible(fields, limit):
    row = _row(request_json=_request(**fields))

    assert describe_erase_status(row, namespace=limit) is None


def test_namespace_erase_is_visible_to_its_own_namespace_not_another():
    row = _row(
        target_key=f"{NAMESPACE_KEY_PREFIX}team-a",
        request_json=json.dumps({"namespace": "team-a"}),
    )

    reply = describe_erase_status(row, namespace="team-a")

    assert reply is not None
    assert reply["target"] == "namespace"
    assert describe_erase_status(row, namespace="team-b") is None


def test_scoped_namespace_erase_is_visible_to_the_scope_not_the_group():
    row = _row(
        target_key=f"{NAMESPACE_KEY_PREFIX}group-a",
        request_json=json.dumps(
            {"namespace": "group-a", "scoped_namespace": "scope-a"}
        ),
    )

    assert describe_erase_status(row, namespace="scope-a") is not None
    assert describe_erase_status(row, namespace="group-a") is None


@pytest.mark.parametrize(
    "row_fields",
    [
        {
            "target_key": f"{NAMESPACE_KEY_PREFIX}default",
            "request_json": json.dumps({"namespace": "   "}),
        },
        {
            "target_key": f"{NAMESPACE_KEY_PREFIX}default",
            "request_json": json.dumps(
                {"namespace": "default", "scoped_namespace": "   "}
            ),
        },
        {"request_json": _request(caller_namespace="   ")},
        {
            "request_json": _request(
                caller_namespace="   ", namespace_keys=["default"]
            )
        },
        {"request_json": _request(namespace_keys=["   "])},
        {"request_json": _request(namespace_keys=[""])},
    ],
    ids=[
        "namespace",
        "scoped_namespace",
        "caller_namespace",
        "caller_with_matching_keys",
        "key_whitespace",
        "key_empty",
    ],
)
def test_whitespace_only_values_are_not_visible_for_default_limit(row_fields):
    row = _row(**row_fields)

    assert describe_erase_status(row, namespace="default") is None


@pytest.mark.parametrize(
    "caller",
    [123, ["team-a"], {"namespace": "team-a"}, True],
    ids=["number", "list", "object", "bool"],
)
def test_wrong_typed_caller_namespace_does_not_fall_through_to_namespace_keys(caller):
    row = _row(request_json=_request(caller_namespace=caller, namespace_keys=["team-a"]))

    assert describe_erase_status(row, namespace="team-a") is None


_LONE_SURROGATE = chr(0xD800)


@pytest.mark.parametrize(
    ("target_key", "raw", "limit"),
    [
        pytest.param(None, "{not json", "team-a", id="bad_json"),
        pytest.param(None, '["team-a"]', "team-a", id="list"),
        pytest.param(None, None, "team-a", id="not_a_string"),
        pytest.param(None, b'{"caller_namespace": "team-a"}', "team-a", id="bytes"),
        pytest.param(
            None,
            json.dumps({"caller_namespace": 7}),
            "team-a",
            id="caller_wrong_type",
        ),
        pytest.param(
            None,
            json.dumps({"namespace_keys": "team-a"}),
            "team-a",
            id="keys_wrong_type",
        ),
        pytest.param(
            None,
            json.dumps({"namespace_keys": ["team-a", 7]}),
            "team-a",
            id="key_wrong_type",
        ),
        pytest.param(
            None,
            json.dumps({"caller_namespace": _LONE_SURROGATE}),
            "team-a",
            id="lone_surrogate_caller",
        ),
        pytest.param(
            f"{NAMESPACE_KEY_PREFIX}team-a",
            json.dumps({"namespace": 7}),
            "team-a",
            id="namespace_wrong_type",
        ),
        pytest.param(
            f"{NAMESPACE_KEY_PREFIX}team-a",
            json.dumps({"scoped_namespace": ["team-a"]}),
            "team-a",
            id="scope_wrong_type",
        ),
        pytest.param(
            f"{NAMESPACE_KEY_PREFIX}team-a",
            json.dumps({"namespace": _LONE_SURROGATE}),
            "team-a",
            id="lone_surrogate_namespace",
        ),
    ],
)
def test_damaged_request_is_hidden_under_a_limit_and_shown_without_one(
    target_key, raw, limit
):
    row = _row(target_key=target_key, request_json=raw)

    assert describe_erase_status(row, namespace=limit) is None
    reply = describe_erase_status(row, namespace=None)
    assert reply is not None
    assert reply["target"] == (
        "namespace" if isinstance(target_key, str) else "memory"
    )


def test_undecodable_request_bytes_in_a_real_journal_row(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    owner = oo.process_owner_token()
    op_id = journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": ["m-1"]}),
        target_uuid="m-1",
        op_id="op-undecodable",
        owner_token=owner,
    )
    journal.mark_committed(
        op_id,
        owner_token=owner,
        erasure_result=ErasureResult(base="erased"),
    )
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET request_json = CAST(X'FF7B22' AS TEXT) "
            "WHERE op_id = ?",
            (op_id,),
        )
        conn.commit()

    row = journal.get(op_id)
    assert row is not None

    assert describe_erase_status(row, namespace="default") is None
    reply = describe_erase_status(row, namespace=None)
    assert reply is not None
    assert reply["op_id"] == op_id
    assert reply["target"] == "memory"
    assert reply["status"] == "finished"
    assert reply["result_recorded"] is True
    assert reply["result"] == {
        "reason": "erased",
        "incomplete_reasons": [],
        "resumed": False,
    }


@pytest.mark.parametrize(
    ("target_key", "expected"),
    [
        (f"{NAMESPACE_KEY_PREFIX}team-a", "namespace"),
        (None, "memory"),
        ("erase|m-1", "memory"),
        (f"prefix{NAMESPACE_KEY_PREFIX}", "memory"),
    ],
    ids=["namespace_key", "no_key", "other_key", "not_prefixed"],
)
def test_target_follows_the_namespace_key_prefix(target_key, expected):
    row = _row(target_key=target_key)

    reply = describe_erase_status(row, namespace=None)

    assert reply is not None
    assert reply["target"] == expected


def test_none_row_is_not_visible():
    assert describe_erase_status(None, namespace=None) is None
    assert describe_erase_status(None, namespace="team-a") is None


@pytest.mark.parametrize(
    "kind",
    ["ENTITY_MERGE", "explicit_erasure", None, 7],
    ids=["merge", "lowercase", "none", "not_text"],
)
def test_other_operation_kinds_are_not_visible(kind):
    row = _row(operation_kind=kind)

    assert describe_erase_status(row, namespace=None) is None
    assert describe_erase_status(row, namespace="team-a") is None


def test_missing_operation_kind_is_not_visible():
    row = _row()
    del row["operation_kind"]

    assert describe_erase_status(row, namespace=None) is None


def test_stored_text_never_appears_in_the_reply():
    canary = "CANARY-SECRET-8c41"
    row = _row(
        op_id="op-safe",
        state="NEEDS_REVIEW",
        target_key=f"{NAMESPACE_KEY_PREFIX}{canary}",
        target_uuid=canary,
        request_json=json.dumps({"namespace": canary}),
        last_error=canary,
        owner_token=canary,
        resolved_by_token=canary,
    )

    limited = describe_erase_status(row, namespace=canary)
    unlimited = describe_erase_status(row, namespace=None)

    assert limited is not None
    assert unlimited is not None
    assert canary not in repr(limited)
    assert canary not in repr(unlimited)
