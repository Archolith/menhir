"""An unfinished namespace erase keeps its scope when its stored request is damaged.

The scope is read back from the erase's recorded NAMESPACE subjects, so a single-memory
erase in that scope is still refused at PREPARE and at claim.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_namespace_block import (
    NamespaceEraseUnfinishedError,
)
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_resend import NAMESPACE_ERASE_UNFINISHED

pytestmark = [pytest.mark.unit]

GROUP = "grp"
SCOPE = "team"
NAMESPACE_OP = "namespace-op"
MEMORY_OP = "memory-op"
REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"
SECRET = "SECRET-STORED-TEXT"

DAMAGED_REQUESTS = [
    pytest.param(f"not json {SECRET}", id="not-json"),
    pytest.param("[1, 2]", id="not-object"),
    pytest.param("null", id="json-null"),
    pytest.param(b"\xff" + SECRET.encode(), id="undecodable"),
    pytest.param(
        json.dumps(
            {"targets": [], "namespace": GROUP, "scoped_namespace": [SCOPE]}
        ),
        id="scope-not-string",
    ),
]


class _Graph:
    """Only the namespace-key lookup the PREPARE check reads."""

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        return [SCOPE]


def _sql(db, statement: str, *params: Any) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(statement, params).fetchall()


def _state(db, op_id: str) -> str:
    [(state,)] = _sql(db, "SELECT state FROM graph_operations WHERE op_id = ?", op_id)
    return state


def _coordinator(tmp_path):
    db = tmp_path / "telemetry.db"
    coord = ErasureCoordinator(
        graph_adapter=_Graph(),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return coord, db


def _damage(db, op_id: str, request_json: str | bytes, state: str) -> None:
    if isinstance(request_json, bytes):
        _sql(
            db,
            "UPDATE graph_operations SET request_json = CAST(? AS TEXT) WHERE op_id = ?",
            request_json,
            op_id,
        )
    else:
        _sql(
            db,
            "UPDATE graph_operations SET request_json = ? WHERE op_id = ?",
            request_json,
            op_id,
        )
    _sql(db, "UPDATE graph_operations SET state = ? WHERE op_id = ?", state, op_id)


def _namespace_row(coord, db, request_json: str | bytes, state: str) -> str:
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps(
            {"targets": [], "namespace": GROUP, "scoped_namespace": SCOPE}
        ),
        target_uuid=None,
        target_key=f"erasure:namespace:{GROUP}",
        op_id=NAMESPACE_OP,
        owner_token="namespace-owner",
    )
    coord.subjects.record_subjects(
        NAMESPACE_OP, [("NAMESPACE", GROUP), ("NAMESPACE", SCOPE)]
    )
    _damage(db, NAMESPACE_OP, request_json, state)
    return NAMESPACE_OP


def _memory_row(journal, op_id: str = MEMORY_OP, keys: list[str] | None = None) -> str:
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps(
            {
                "targets": ["root"],
                "namespace": None,
                "caller_namespace": None,
                "namespace_keys": keys if keys is not None else [SCOPE],
            }
        ),
        target_uuid="root",
        target_key=None,
        op_id=op_id,
        owner_token="memory-owner",
    )
    return op_id


def _make_claimable(coord, db, op_id: str, claim: str) -> None:
    if claim == "ended":
        _sql(
            db,
            "UPDATE graph_operations SET erasure_attempt_ended_token = owner_token "
            "WHERE op_id = ?",
            op_id,
        )
        return
    _sql(
        db,
        "UPDATE graph_operations SET owner_token = ?, "
        "owner_lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE op_id = ?",
        REMOTE,
        op_id,
    )
    assert coord.journal.attest_owner_death(
        op_id, attested_by="test", expected_owner_token=REMOTE
    )


@pytest.mark.parametrize("state", ["PREPARED", "NEEDS_REVIEW"])
@pytest.mark.parametrize("damaged", DAMAGED_REQUESTS)
def test_prepare_refuses_a_memory_erase_in_the_damaged_scope(tmp_path, state, damaged):
    coord, db = _coordinator(tmp_path)
    namespace_op = _namespace_row(coord, db, damaged, state)

    out = coord.erase_memory("root")

    assert (out["reason"], out["op_id"]) == (NAMESPACE_ERASE_UNFINISHED, namespace_op)
    assert SECRET not in str(out)
    assert _state(db, namespace_op) == state
    assert _sql(db, "SELECT op_id FROM graph_operations") == [(namespace_op,)]


@pytest.mark.parametrize("state", ["PREPARED", "NEEDS_REVIEW"])
@pytest.mark.parametrize("claim", ["ended", "abandoned"])
@pytest.mark.parametrize("damaged", DAMAGED_REQUESTS)
def test_claim_refuses_a_memory_erase_in_the_damaged_scope(
    tmp_path, state, claim, damaged
):
    coord, db = _coordinator(tmp_path)
    memory_op = _memory_row(coord.journal)
    namespace_op = _namespace_row(coord, db, damaged, state)
    _make_claimable(coord, db, memory_op, claim)
    [(owner,)] = _sql(
        db, "SELECT owner_token FROM graph_operations WHERE op_id = ?", memory_op
    )
    token = oo.new_claim_token()

    with pytest.raises(NamespaceEraseUnfinishedError) as caught:
        if claim == "ended":
            coord.journal.claim_ended_erasure(
                memory_op, owner_token=token, ignore_delay=True
            )
        else:
            coord.journal.claim_abandoned_operation(memory_op, owner_token=token)

    assert caught.value.op_id == namespace_op
    assert SECRET not in str(caught.value)
    assert _state(db, namespace_op) == state
    assert _state(db, memory_op) == "PREPARED"
    assert _sql(
        db, "SELECT owner_token FROM graph_operations WHERE op_id = ?", memory_op
    ) == [(owner,)]
    assert _sql(
        db,
        "SELECT 1 FROM graph_operation_claims WHERE op_id = ? AND claim_token = ?",
        memory_op,
        token,
    ) == []


@pytest.mark.parametrize(
    "payload, wanted, refused",
    [
        pytest.param(
            {"targets": [], "namespace": GROUP, "scoped_namespace": SCOPE},
            ["other"],
            False,
            id="healthy-scoped-ignores-subjects",
        ),
        pytest.param(
            {"targets": [], "namespace": GROUP, "scoped_namespace": None},
            [SCOPE],
            False,
            id="healthy-unscoped-ignores-subjects",
        ),
        pytest.param(
            {"targets": [], "namespace": GROUP, "scoped_namespace": SCOPE},
            [SCOPE],
            True,
            id="healthy-scoped-still-refuses-its-scope",
        ),
    ],
)
def test_healthy_requests_keep_their_stored_scope(tmp_path, payload, wanted, refused):
    coord, _db = _coordinator(tmp_path)
    coord.journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps(payload),
        target_uuid=None,
        target_key=f"erasure:namespace:{GROUP}",
        op_id=NAMESPACE_OP,
        owner_token="namespace-owner",
    )
    coord.subjects.record_subjects(
        NAMESPACE_OP,
        [("NAMESPACE", GROUP), ("NAMESPACE", SCOPE), ("NAMESPACE", "other")],
    )

    if refused:
        with pytest.raises(NamespaceEraseUnfinishedError) as caught:
            _memory_row(coord.journal, keys=wanted)
        assert caught.value.op_id == NAMESPACE_OP
    else:
        assert _memory_row(coord.journal, keys=wanted) == MEMORY_OP


@pytest.mark.parametrize(
    "subjects",
    [
        pytest.param(None, id="no-subject-table"),
        pytest.param([("NODE_UUID", "some-node")], id="no-namespace-rows"),
    ],
)
def test_damaged_erase_without_recorded_subjects_blocks_every_key(tmp_path, subjects):
    db = tmp_path / "telemetry.db"
    journal = GraphOperationsJournal(db_path=db)
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps(
            {"targets": [], "namespace": GROUP, "scoped_namespace": SCOPE}
        ),
        target_uuid=None,
        target_key=f"erasure:namespace:{GROUP}",
        op_id=NAMESPACE_OP,
        owner_token="namespace-owner",
    )
    if subjects is not None:
        ErasureSubjectStore(db_path=db).record_subjects(NAMESPACE_OP, subjects)
    _damage(db, NAMESPACE_OP, "not json", "PREPARED")
    if subjects is None:
        assert _sql(
            db,
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'erasure_subjects'",
        ) == []

    for index, keys in enumerate(([SCOPE], ["other"])):
        with pytest.raises(NamespaceEraseUnfinishedError) as caught:
            _memory_row(journal, op_id=f"{MEMORY_OP}-{index}", keys=keys)
        assert caught.value.op_id == NAMESPACE_OP
