"""A replayed erase takes the fence under a new attempt id (ADR 0028 decision 6).

Each case starts from a first attempt that failed, on the rig of ``test_erasure_attempt_wiring``.
"""

from __future__ import annotations

import inspect
import sqlite3
from typing import Any

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence_attempts import ErasureAttemptLostError, attempt_entry
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.namespace_erase_members import (
    ErasureUnlistedMembersError,
    NamespaceMembers,
    member_hash,
)
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ErasureCoordinator
from tests.erasure_retry_claim import claim_for_retry
from tests.test_erasure_attempt_wiring import SHAPES, _Fences, _Graph, _Rig, _fail

pytestmark = [pytest.mark.unit]


class _ReplayFences(_Fences):
    """Adds the two takes a replay uses when it must not seal again."""

    def __init__(self) -> None:
        super().__init__()
        self.takes: list[tuple[str, str]] = []
        self.markers: set[str] = set()

    def _take(self, kind: str, op_id: str, attempt_id: str, owns: Any) -> int:
        if not owns():
            raise ErasureAttemptLostError("not owned")
        self.takes.append((kind, attempt_id))
        if op_id not in self.entry()[0]:
            return 0
        self.replace(op_id, attempt_id)
        return 1

    def take_attempt_for_memory_replay(self, op_id, attempt_id, owns):
        return self._take("memory", op_id, attempt_id, owns)

    def take_attempt_for_namespace_replay(self, op_id, attempt_id, owns):
        return self._take("namespace", op_id, attempt_id, owns)

    def sealed_closure_uuids(self, op_id):
        return set(self.markers)


class _ListedGraph(_Graph):
    """The namespace delete refuses a member outside the attempt's list, as the real one does."""

    def delete_namespace(self, group_id, *, namespace=None, attempt=None):
        members = None if attempt is None else attempt.members
        if members is not None:
            unlisted = set(self.member_lists[0]) - members.node_uuids
            if unlisted:
                self.attempts.append(attempt)
                raise ErasureUnlistedMembersError(len(unlisted), 0)
        return super().delete_namespace(group_id, namespace=namespace, attempt=attempt)


class _ReplayRig(_Rig):
    def __init__(self, tmp_path) -> None:
        super().__init__(tmp_path)
        self.fences = _ReplayFences()
        self.graph = _ListedGraph(self.fences)
        self.coord.graph_adapter = self.graph

    def crash(self, shape: str, point: str = "before_delete") -> str:
        """A first attempt that fails at ``point``; returns its op id with the logs cleared."""
        self.graph.hooks[point] = _fail
        with pytest.raises(RuntimeError, match="injected"):
            self.erase(shape)
        self.graph.hooks.clear()
        self.graph.events.clear()
        self.graph.attempts.clear()
        return self.row()["op_id"]

    def outcome(self, **kwargs: Any) -> str:
        claim_for_retry(self.coord.journal)
        row = self.row()
        return self.coord.replay_prepared_row(row, owner_token=row["owner_token"], **kwargs)[0]

    def unpurged(self) -> int:
        [(count,)] = self.sql("SELECT COUNT(*) FROM erasure_subjects WHERE purged_at IS NULL")
        return count

    def assert_quarantined_and_closed(self, op_id: str) -> None:
        assert self.row()["state"] == "NEEDS_REVIEW"
        assert self.fences.entry()[0] == [op_id]
        assert self.fences.released == []
        assert self.unpurged() > 0


@pytest.mark.parametrize("shape", SHAPES)
def test_a_replay_writes_and_releases_under_its_own_new_attempt(tmp_path, shape):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(shape)
    [first] = rig.fences.attempts

    assert rig.outcome() == "REPLAYED"

    second = rig.fences.attempts[-1]
    assert second and second != first
    assert {a.attempt_id for a in rig.graph.attempts} == {second}
    assert rig.fences.released == [(op_id, second)]
    assert rig.fences.entry() == ([], [])


def test_a_memory_replay_with_markers_takes_over_without_sealing_again(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("memory")
    rig.fences.markers = {"root"}
    sealed = list(rig.fences.attempts)

    assert rig.outcome() == "REPLAYED"

    [(kind, taken)] = rig.fences.takes
    assert kind == "memory" and rig.fences.attempts == sealed
    assert rig.fences.released == [(op_id, taken)]


def test_a_recorded_namespace_step_with_an_open_fence_deletes_and_releases_nothing(
    tmp_path, monkeypatch
):
    rig = _ReplayRig(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(
            "menhir.services.erasure_coordinator.purge_content", lambda *a, **k: _fail()
        )
        with pytest.raises(RuntimeError):
            rig.erase("namespace")
    assert rig.fences.entry() == ([], [])  # released after the record, before the purge
    sealed, released = list(rig.fences.attempts), list(rig.fences.released)
    rig.graph.events.clear()

    assert rig.outcome() == "REPLAYED"

    assert [kind for kind, _ in rig.fences.takes] == ["namespace"]
    assert rig.fences.attempts == sealed and rig.fences.released == released
    assert rig.graph.events == []


@pytest.mark.parametrize("shape", SHAPES)
def test_a_replay_that_fails_again_stays_closed(tmp_path, shape):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(shape)
    rig.graph.hooks["during_delete"] = _fail

    with pytest.raises(RuntimeError):
        rig.outcome()

    assert rig.fences.released == [] and rig.fences.entry()[0] == [op_id]
    assert rig.row()["state"] == "PREPARED"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("point", ["before_delete", "after_delete"])
def test_a_replaced_replay_releases_nothing_and_writes_nothing(tmp_path, shape, point):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(shape)
    later = "before_scrub" if shape == "memory" else "before_turns"
    rig.graph.hooks[point if point == "before_delete" else later] = lambda: rig.fences.replace(op_id)
    before = rig.row()["last_error"]

    with pytest.raises(ErasureAttemptLostError):
        rig.outcome()

    assert rig.fences.released == []
    assert rig.fences.entry() == ([op_id], [attempt_entry(op_id, "B")])
    assert rig.row()["state"] == "PREPARED" and rig.row()["last_error"] == before


@pytest.mark.parametrize("shape", SHAPES)
def test_a_replay_that_lost_the_row_before_its_seal_changes_no_fence(tmp_path, shape):
    rig = _ReplayRig(tmp_path)
    rig.crash(shape)
    entry = rig.fences.entry()
    rig.fences.on_seal = lambda _op: rig.steal()

    with pytest.raises(ErasureAttemptLostError):
        rig.outcome()

    assert rig.fences.entry() == entry and rig.graph.events == []


@pytest.mark.parametrize("shape", SHAPES)
def test_a_row_the_dispatcher_claimed_is_owned_by_its_replay(tmp_path, shape):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(shape)
    stale = rig.row()
    remote = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"
    rig.sql(
        "UPDATE graph_operations SET owner_token = ?, owner_lease_expires_at = '2000-01-01T00:00:00+00:00'",
        remote,
    )
    stale["owner_token"] = remote
    journal = rig.coord.journal
    assert journal.attest_owner_death(
        op_id, attested_by="test", expected_owner_token=stale["owner_token"]
    )
    token = oo.new_claim_token()
    assert journal.claim_abandoned_operation(op_id, owner_token=token)

    # The dispatcher hands over the row it listed before the claim.
    assert rig.coord.replay_prepared_row(stale, owner_token=token)[0] == "REPLAYED"
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("shape", SHAPES)
def test_a_row_an_operator_reopened_is_owned_by_its_replay(tmp_path, shape):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash(shape)
    stale = rig.row()
    rig.coord.journal.mark_needs_review(op_id, owner_token=stale["owner_token"])
    token = oo.new_claim_token()
    assert rig.coord.journal.reopen_quarantined_erasure(op_id, owner_token=token, operator="me")

    assert rig.coord.replay_prepared_row(stale, owner_token=token)[0] == "REPLAYED"
    assert rig.fences.entry() == ([], [])


def test_a_namespace_replay_is_held_to_the_stored_list_and_quarantines_a_new_member(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.member_lists = [["n-1", "n-new"]]

    assert rig.outcome() == "DRIFTED"

    rig.assert_quarantined_and_closed(op_id)
    [attempt] = rig.graph.attempts
    assert attempt.members == NamespaceMembers(
        frozenset({"n-1"}), frozenset({member_hash("uuid|n-1")}), 0
    )
    assert "n-new" not in rig.subjects("NODE_UUID")  # a replay adds no member
    assert rig.row()["last_error"] == "unlisted_members: unlisted=1 unidentified=0"
    assert rig.graph.events == []


def test_a_refused_turn_purge_quarantines_after_the_delete_succeeded(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")

    def refuse() -> None:
        raise ErasureUnlistedMembersError(1, 0)

    rig.graph.hooks["before_turns"] = refuse

    assert rig.outcome() == "DRIFTED"

    assert rig.graph.events == ["delete"]
    rig.assert_quarantined_and_closed(op_id)


def test_an_erase_from_an_older_version_has_an_empty_list_and_deletes_nothing(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql("DELETE FROM erasure_subjects WHERE subject_type = 'GRAPH_MEMBER'")

    assert rig.outcome() == "DRIFTED"

    [attempt] = rig.graph.attempts
    assert attempt.members == NamespaceMembers(frozenset(), frozenset(), 0)
    assert rig.graph.events == []
    rig.assert_quarantined_and_closed(op_id)


@pytest.mark.parametrize("damaged", ["garbage", "uuid|abc"])
def test_a_damaged_stored_hash_quarantines_before_the_seal(tmp_path, damaged):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql(
        "UPDATE erasure_subjects SET subject_value = ? WHERE subject_type = 'GRAPH_MEMBER'",
        damaged,
    )
    sealed = list(rig.fences.attempts)

    assert rig.outcome() == "DRIFTED"

    assert rig.fences.attempts == sealed and rig.fences.takes == []
    assert rig.graph.attempts == []
    rig.assert_quarantined_and_closed(op_id)


def test_a_member_list_that_cannot_be_read_is_an_ordinary_failure(tmp_path, monkeypatch):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    real = ErasureSubjectStore.fetch_subjects

    def locked(self, *args, **kwargs):
        if inspect.stack()[1].function == "_stored_members":
            raise sqlite3.OperationalError("database is locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ErasureSubjectStore, "fetch_subjects", locked)

    with pytest.raises(sqlite3.OperationalError):
        rig.outcome()

    assert rig.row()["state"] == "PREPARED" and rig.fences.entry()[0] == [op_id]
    assert rig.graph.attempts == []


def test_include_newer_records_the_new_members_before_it_deletes_unheld(tmp_path):
    rig = _ReplayRig(tmp_path)
    rig.crash("namespace")
    rig.graph.member_lists = [["n-1", "n-new"]]
    rig.graph.hooks["during_delete"] = _fail

    with pytest.raises(RuntimeError):
        rig.outcome(include_newer=True)

    assert [a.members for a in rig.graph.attempts] == [None]
    assert "n-new" in rig.subjects("NODE_UUID")
    assert member_hash("uuid|n-new") in rig.subjects("GRAPH_MEMBER")

    # The recorded list now names it, so an ordinary replay finishes.
    rig.graph.hooks.clear()
    assert rig.outcome() == "REPLAYED"
    assert rig.fences.entry() == ([], [])


def test_the_dry_run_counts_a_member_known_only_by_hash_as_recorded(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql("DELETE FROM erasure_subjects WHERE subject_type = 'NODE_UUID'")
    rig.graph.member_lists = [["n-1", "n-new"]]

    assert rig.coord.namespace_graph_step_status(op_id) == (False, 1)
    assert rig.coord.is_namespace_erase_without_record(op_id)


def test_member_hashes_are_not_counted_as_subjects_for_the_operator(tmp_path):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.coord.journal.mark_needs_review(op_id, owner_token=rig.row()["owner_token"])

    res = ops.complete_erasure(
        rig.coord.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id, by="me"
    )

    [(others,)] = rig.sql(
        "SELECT COUNT(*) FROM erasure_subjects WHERE subject_type != 'GRAPH_MEMBER'"
    )
    assert res["subjects_total"] == others


def test_complete_erasure_passes_include_newer_to_the_replay(tmp_path, monkeypatch):
    rig = _ReplayRig(tmp_path)
    op_id = rig.crash("namespace")
    rig.coord.journal.mark_needs_review(op_id, owner_token=rig.row()["owner_token"])
    rig.graph.member_lists = [["n-1", "n-new"]]
    seen: list[bool] = []
    real = ErasureCoordinator.replay_prepared_row

    def spy(self, row, **kwargs):
        seen.append(kwargs.get("include_newer", False))
        return real(self, row, **kwargs)

    monkeypatch.setattr(ErasureCoordinator, "replay_prepared_row", spy)

    res = ops.complete_erasure(
        rig.coord.journal, {"EXPLICIT_ERASURE": rig.coord}, op_id,
        by="me", apply=True, include_newer=True,
    )

    assert res["ok"] and seen == [True]
    assert rig.row()["state"] == "COMMITTED"
    assert rig.graph.events == ["delete", "turns"]
    assert rig.fences.entry() == ([], [])


def _fail_first_purge(rig: _ReplayRig, monkeypatch) -> None:
    """A memory erase whose graph step is recorded and whose sidecar purge failed."""
    with monkeypatch.context() as patched:
        patched.setattr(
            "menhir.services.erasure_coordinator.purge_content", lambda *a, **k: _fail()
        )
        with pytest.raises(RuntimeError):
            rig.erase("memory")
    rig.graph.events.clear()


@pytest.mark.parametrize("markers", [set(), {"root"}], ids=["no-markers", "markers"])
def test_a_recorded_memory_step_with_an_open_fence_deletes_and_closes_nothing(
    tmp_path, monkeypatch, markers
):
    rig = _ReplayRig(tmp_path)
    _fail_first_purge(rig, monkeypatch)
    assert rig.fences.entry() == ([], [])
    rig.fences.markers = markers
    sealed, released = list(rig.fences.attempts), list(rig.fences.released)

    assert rig.outcome() == "REPLAYED"

    assert [kind for kind, _ in rig.fences.takes] == ["namespace"]  # the listing-only take
    assert rig.fences.attempts == sealed and rig.fences.released == released
    assert rig.graph.events == []
    assert rig.row()["state"] == "COMMITTED"


def test_a_recorded_memory_step_under_a_held_fence_deletes_again(tmp_path, monkeypatch):
    rig = _ReplayRig(tmp_path)
    rig.fences.release_error = True
    _fail_first_purge(rig, monkeypatch)
    [op_id] = rig.fences.entry()[0]
    rig.fences.release_error = False

    assert rig.outcome() == "REPLAYED"

    assert rig.graph.events == ["delete", "scrub"]
    assert [released for released, _ in rig.fences.released] == [op_id]
    assert rig.fences.entry() == ([], [])


def _failing_subject_read(rig: _ReplayRig, monkeypatch, code: int) -> None:
    def read(*_args: Any, **_kwargs: Any) -> None:
        error = sqlite3.OperationalError("SECRET-DETAIL")
        error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(rig.coord.subjects, "fetch_subjects", read)


#: 517 and 262 are extended codes (BUSY_SNAPSHOT, LOCKED_SHAREDCACHE).
@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, 517, 262])
def test_a_busy_subject_read_fails_the_replay_without_quarantine(tmp_path, monkeypatch, code):
    rig = _ReplayRig(tmp_path)
    rig.crash("memory")
    _failing_subject_read(rig, monkeypatch, code)

    with pytest.raises(sqlite3.OperationalError):
        rig.outcome()

    assert rig.row()["state"] == "PREPARED"
    assert rig.coord.classify_prepared_row(rig.row())[0] == "WOULD_NEEDS_REVIEW"


def test_another_subject_read_error_still_quarantines(tmp_path, monkeypatch):
    rig = _ReplayRig(tmp_path)
    rig.crash("memory")
    _failing_subject_read(rig, monkeypatch, sqlite3.SQLITE_CORRUPT)

    assert rig.outcome() == "DRIFTED"

    assert rig.row()["state"] == "NEEDS_REVIEW"
