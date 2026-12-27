"""The counting "resolve overlapping versions" step after an erase has marked a source turn.

Both engines; Neo4j through ``test_neo4j_repo`` and FalkorDBLite through a per-test repository.
Only the real adapter, record path, erase coordinator, counting runner and the step are used.
"""

from __future__ import annotations

import json
import re
import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.count_decide import (
    DECIDE_K,
    MAX_DECIDE_ATTEMPTS,
    REDECIDE_COOLDOWN_S,
)
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
from menhir.services import counting_consolidation
from menhir.services.counting_consolidation import (
    CountingConsolidationConfig,
    run_counting_consolidation,
)
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from tests._falkor_indexes import build_installed_indexes

pytestmark = [pytest.mark.online]

_OLD = "cv1"
_NEW = "cv2"
_SCALAR_PV = "sv1"
_VALID_AT = "2026-07-20T00:00:00+00:00"
_FUTURE_CURSOR = "2099-01-01T00:00:00+00:00"
_TEXT = "I went to the gym and I swam at the pool and I ran on the track"
_Q_A = "I went to the gym"
_Q_B = "went to the gym and I swam"
_Q_C = "to the gym and I swam at the pool"
_Q_D = "I swam at the pool"
_Q_E = "I ran on the track"
_Q_S = "I went"


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path, *, native_dates: bool) -> None:
        self.repo = repo
        self.time = "datetime({})" if native_dates else "{}"
        self.ns = f"caerase-{uuidlib.uuid4().hex[:10]}"
        self.adapter = MemoryGraphAdapter(
            neo4j=repo, counting_enabled=True, counting_match_enabled=False
        )
        if native_dates:
            self.adapter.bootstrap_phase_one()
            self.adapter.activate_scalar_state()
        self.db = tmp_path / "counting-after-erase.db"
        McpTelemetryStore(db_path=self.db)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=self.db)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=ErasureSubjectStore(db_path=self.db),
        )


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Rig]:
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path, native_dates=True)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(
        tmp_path / "counting-after-erase.rdb", database="menhir_counting_after_erase_test"
    )
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path, native_dates=False)
    finally:
        repo.close(force=True)


def _span(quote: str) -> tuple[int, int]:
    start = _TEXT.index(quote)
    return start, start + len(quote)


def _subject(rig: _Rig) -> str:
    subject = rig.adapter.ensure_self_entity(rig.ns)
    assert subject
    return str(subject)


def _turn(rig: _Rig, text: str = _TEXT) -> str:
    return str(
        rig.adapter.record_turn_evidence(text=text, role="user", namespace=rig.ns)["turn_id"]
    )


def _claim(
    anchor: str,
    subject: str,
    namespace: str,
    *,
    span: tuple[int, int],
    attribute: str,
    value: Any,
    version: str,
    operation: str = "occurrence",
    ordinal: int = 1,
    stated_span: str,
    tier: str = "user",
    importance: str = "tracked",
    count_object: str = "gym visit",
) -> TypedAssertion:
    extra: dict[str, Any] = {}
    if operation == "occurrence":
        extra["importance"] = importance
        extra["count_object"] = count_object
    return TypedAssertion(
        subject_uuid=subject,
        subject_display="user",
        attribute=attribute,
        scope="",
        value_kind="count",
        unit="",
        operation=operation,
        value=value,
        stated_span=stated_span,
        span_start=span[0],
        span_end=span[1],
        claim_ordinal=ordinal,
        episode_uuid=anchor,
        valid_at=_VALID_AT,
        learned_at=_VALID_AT,
        evidence_tier=tier,
        perceiver_version=version,
        namespace=namespace,
        **extra,
    )


def _record(rig: _Rig, turn: str, subject: str, **kwargs: Any) -> dict[str, Any]:
    assertion = _claim(turn, subject, rig.ns, **kwargs)
    epoch = int(rig.adapter.read_gate_fence(rig.ns).epoch)
    return dict(rig.adapter.record_typed_assertion(assertion, read_epoch=epoch))


def _occurrence(
    rig: _Rig,
    turn: str,
    subject: str,
    quote: str,
    *,
    version: str,
    attribute: str = "gym_visit_count",
) -> str:
    rec = _record(
        rig,
        turn,
        subject,
        span=_span(quote),
        attribute=attribute,
        value=1,
        version=version,
        stated_span=quote,
        count_object="gym visit",
    )
    assert rec["binding_pending"] is False
    return str(rec["assertion_id"])


def _scalar_claim(rig: _Rig, turn: str, subject: str) -> str:
    rec = _record(
        rig,
        turn,
        subject,
        span=_span(_Q_S),
        attribute="owned",
        value=5,
        version=_SCALAR_PV,
        operation="absolute",
        ordinal=0,
        stated_span=_Q_S,
    )
    return str(rec["assertion_id"])


def _age(rig: _Rig, assertion_id: str, at: str) -> None:
    rig.repo.execute(
        f"MATCH (a:TypedAssertion {{assertion_id: $a}}) "
        f"SET a.recorded_at = {rig.time.format('$at')}",
        params={"a": assertion_id, "at": at},
    )


def _scalar_cursor(rig: _Rig, turn: str) -> None:
    rig.adapter.advance_scalar_cursor(
        rig.ns,
        cursor_at=_FUTURE_CURSOR,
        cursor_uuid=turn,
        perceiver_version=_SCALAR_PV,
        at=datetime.now(UTC).isoformat(),
    )


class _CountingLlm:
    def __init__(self, plans: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.plans = dict(plans or {})
        self.calls = 0

    def __call__(self, system: str, user: str) -> str:
        self.calls += 1
        log = user.rsplit("\n\n", 1)[-1]
        envelopes: list[dict[str, Any]] = []
        for raw_index, content in re.findall(r"^\[(\d+)\] (.*)$", log, flags=re.MULTILINE):
            observations = [
                {
                    "subject": "user",
                    "scope": "",
                    "value_kind": "count",
                    "unit": "",
                    "operation": "occurrence",
                    "value": 1,
                    "importance": "tracked",
                    **observation,
                }
                for observation in self.plans.get(content, [])
            ]
            envelopes.append({"episode": int(raw_index), "observations": observations})
        return json.dumps(envelopes)


def _plan(*observations: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {_TEXT: list(observations)}


def _obs(quote: str, *, attribute: str = "gym_visit_count") -> dict[str, Any]:
    return {"attribute": attribute, "stated_span": quote}


def _run(
    rig: _Rig,
    llm: _CountingLlm,
    *,
    version: str = _OLD,
    call_budget: int | None = None,
    batch_size: int = 500,
) -> dict[str, Any]:
    return run_counting_consolidation(
        rig.adapter,
        namespaces=[rig.ns],
        counting_llm=llm,
        build_episodes=lambda rows: [
            SimpleNamespace(uuid=str(row["uuid"]), content=str(row["content"]))
            for row in rows
        ],
        k=1,
        threshold=1.0,
        call_budget=call_budget,
        embed=None,
        config=CountingConsolidationConfig(
            perceiver_version=version,
            scalar_perceiver_version=_SCALAR_PV,
            extract_v2=False,
            match=False,
            batch_size=batch_size,
            lease_seconds=600,
            max_namespaces=200,
        ),
    )


def _live(rig: _Rig, turn: str) -> list[tuple[str, str]]:
    rows = rig.repo.execute(
        "MATCH (:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion) "
        "WHERE a.episode_uuid = $t AND a.namespace = $ns "
        "AND coalesce(a.claim_ordinal, 0) = 1 "
        "AND NOT coalesce(a.superseded, false) "
        "RETURN a.assertion_id AS assertion_id, a.perceiver_version AS version",
        params={"t": turn, "ns": rig.ns},
    )
    return sorted((str(r["assertion_id"]), str(r.get("version") or "")) for r in rows)


def _is_current(rig: _Rig, assertion_id: str) -> bool:
    rows = rig.repo.execute(
        "MATCH (:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion {assertion_id: $a}) "
        "RETURN count(a) AS c",
        params={"a": assertion_id},
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _superseded(rig: _Rig, assertion_id: str) -> bool:
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) "
        "RETURN coalesce(a.superseded, false) AS superseded",
        params={"a": assertion_id},
    )
    return bool(rows and rows[0]["superseded"] is True)


def _view_count(rig: _Rig, subject: str, attribute: str) -> int:
    rows = rig.repo.execute(
        "MATCH (n:Entity {view_kind: 'scalar_state', view_subject_uuid: $s, group_id: $ns}) "
        "WHERE coalesce(n.view_current, true) AND n.scalar_basis = 'counted' "
        "AND n.ss_attribute = $attr "
        "RETURN n.ss_value AS value",
        params={"s": subject, "ns": rig.ns, "attr": attribute},
    )
    return sum(int(float(row["value"])) for row in rows)


def _total_count(rig: _Rig, subject: str) -> int:
    rows = rig.repo.execute(
        "MATCH (n:Entity {view_kind: 'scalar_state', view_subject_uuid: $s, group_id: $ns}) "
        "WHERE coalesce(n.view_current, true) AND n.scalar_basis = 'counted' "
        "RETURN n.ss_value AS value",
        params={"s": subject, "ns": rig.ns},
    )
    return sum(int(float(row["value"])) for row in rows)


def _erase_mark(rig: _Rig, assertion_id: str, turn: str) -> None:
    outcome = rig.coord.erase_memory(assertion_id)
    assert outcome["reason"] == ERASED
    assert turn in outcome.get("derived", {}).get("reread_blocked_sources", [])


def _seed_watermark(rig: _Rig) -> None:
    claim = rig.adapter.claim_counting_namespace(
        rig.ns, run_id="seed-watermark", lease_seconds=600,
        now=datetime.now(UTC).isoformat(),
    )
    assert claim is not None
    rig.adapter.release_counting_claim(
        rig.ns, run_id="seed-watermark", incarnation=str(claim["incarnation"])
    )


def _watermark(rig: _Rig) -> tuple[Any, Any] | None:
    rows = rig.repo.execute(
        "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) "
        "RETURN w.epoch AS epoch, w.incarnation AS incarnation",
        params={"ns": rig.ns},
    )
    if not rows:
        return None
    return rows[0].get("epoch"), rows[0].get("incarnation")


def _resolve_direct(rig: _Rig, *, match: bool = False) -> set[tuple[str, str]]:
    failed: set[tuple[str, str]] = set()
    counting_consolidation._resolve_overlapping_versions(
        rig.adapter,
        rig.adapter.scalar_state_service(),
        namespaces=[rig.ns],
        run_id="resolve-direct",
        limit=50,
        lease_seconds=600,
        history=False,
        failed=failed,
        match=match,
    )
    return failed


def _rebuild_view(rig: _Rig, subject: str) -> None:
    result = rig.adapter.scalar_state_service().rebuild_scalar_state(
        subject, namespace=rig.ns
    )
    assert result.get("complete") is True, result


# --------------------------------------------------------------------------- 1. three routes
@pytest.mark.parametrize("route", ["erase_before_retire", "erase_mid_page", "crash_then_erase"])
def test_three_erase_routes_leave_one_live_row_and_count(
    rig: _Rig, route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    erased = {"done": False}
    # Another attribute: the fold already merges two rows of one message with the same one.
    new_reading = _obs(_Q_B, attribute="workout_count")

    def erase_scalar() -> None:
        if not erased["done"]:
            erased["done"] = True
            _erase_mark(rig, scalar_id, turn)

    real_retire = rig.adapter.retire_prior_version_occurrences
    if route == "erase_before_retire":
        def retire_after_erase(*args: Any, **kwargs: Any) -> Any:
            erase_scalar()
            return real_retire(*args, **kwargs)

        monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", retire_after_erase)
        llm = _CountingLlm(_plan(new_reading))
    elif route == "erase_mid_page":
        real_record = rig.adapter.record_typed_assertion

        def record_then_erase(assertion: TypedAssertion, *, read_epoch: int) -> dict[str, Any]:
            rec = real_record(assertion, read_epoch=read_epoch)
            erase_scalar()
            return rec

        monkeypatch.setattr(rig.adapter, "record_typed_assertion", record_then_erase)
        llm = _CountingLlm(_plan(new_reading, _obs(_Q_C)))
    else:
        def crash_retire(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("injected crash after storing")

        monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", crash_retire)
        llm = _CountingLlm(_plan(new_reading))

    _run(rig, llm, version=_NEW)
    assert erased["done"] or route == "crash_then_erase"  # the route itself must have fired
    erase_scalar()
    monkeypatch.undo()

    live_before = _live(rig, turn)
    assert sorted(version for _, version in live_before) == [_OLD, _NEW]
    new_ids = [aid for aid, version in live_before if version == _NEW]
    assert len(new_ids) == 1
    listed = rig.adapter.overlapping_version_occurrences(None)  # the all-namespaces reader
    assert {old_id, new_ids[0]} <= {str(row["assertion_id"]) for row in listed}
    _rebuild_view(rig, subject)
    assert _total_count(rig, subject) == 2  # the double count

    next_llm = _CountingLlm()
    result = _run(rig, next_llm, version=_NEW)

    assert next_llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == [(old_id, _OLD)]
    assert _is_current(rig, old_id)
    assert not _superseded(rig, old_id)
    assert not _is_current(rig, new_ids[0])
    assert _superseded(rig, new_ids[0])
    assert _view_count(rig, subject, "gym_visit_count") == 1
    assert _total_count(rig, subject) == 1


# --------------------------------------------------------------------------- 2. A -> B -> A
def test_revived_a_crash_erase_keeps_the_older_b_row(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    scalar_id = _scalar_claim(rig, turn, subject)

    first = _CountingLlm(_plan(_obs(_Q_A)))
    _run(rig, first, version=_OLD)
    assert first.calls == 1
    (a_first,) = _live(rig, turn)
    assert a_first[1] == _OLD
    _age(rig, a_first[0], "2020-01-01T00:00:00+00:00")

    second = _CountingLlm(_plan(_obs(_Q_B)))
    _run(rig, second, version=_NEW)
    assert second.calls == 1
    (b_row,) = _live(rig, turn)
    assert b_row[1] == _NEW
    _age(rig, b_row[0], "2021-01-01T00:00:00+00:00")

    real_retire = rig.adapter.retire_prior_version_occurrences

    def crash_retire(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected crash in revived A")

    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", crash_retire)
    third = _CountingLlm(_plan(_obs(_Q_A)))  # same span as the first read: revives that row
    _run(rig, third, version=_OLD)
    assert third.calls == 1
    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", real_retire)

    live_before = _live(rig, turn)
    assert sorted(version for _, version in live_before) == [_OLD, _NEW]
    revived = [aid for aid, version in live_before if version == _OLD]
    assert revived == [a_first[0]]  # recorded before B: only expired_at makes it the newer reading

    _erase_mark(rig, scalar_id, turn)
    next_llm = _CountingLlm()
    result = _run(rig, next_llm, version=_OLD)

    assert next_llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == [b_row]
    assert _is_current(rig, b_row[0])
    assert not _is_current(rig, revived[0])
    assert _superseded(rig, revived[0])
    assert _view_count(rig, subject, "gym_visit_count") == 1


# --------------------------------------------------------------------------- 3. flag back to A
def test_flag_back_to_a_before_the_step_keeps_the_a_row(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    scalar_id = _scalar_claim(rig, turn, subject)

    first = _CountingLlm(_plan(_obs(_Q_A)))
    _run(rig, first, version=_OLD)
    (a_row,) = _live(rig, turn)
    assert a_row[1] == _OLD
    _age(rig, a_row[0], "2020-01-01T00:00:00+00:00")

    real_retire = rig.adapter.retire_prior_version_occurrences

    def crash_retire(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected crash in partial B")

    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", crash_retire)
    second = _CountingLlm(_plan(_obs(_Q_B)))
    _run(rig, second, version=_NEW)
    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", real_retire)
    assert sorted(version for _, version in _live(rig, turn)) == [_OLD, _NEW]

    _erase_mark(rig, scalar_id, turn)
    next_llm = _CountingLlm()
    result = _run(rig, next_llm, version=_OLD)

    assert next_llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == [a_row]
    assert _is_current(rig, a_row[0])
    assert not _superseded(rig, a_row[0])
    assert _view_count(rig, subject, "gym_visit_count") == 1


# --------------------------------------------------------------------------- 4. sentence-wide row
def test_sentence_wide_new_row_over_two_old_rows_retires_only_the_new_row(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_gym = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    old_swim = _occurrence(
        rig, turn, subject, _Q_D, version=_OLD, attribute="swim_visit_count"
    )
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_gym, "2020-01-01T00:00:00+00:00")
    _age(rig, old_swim, "2021-01-01T00:00:00+00:00")

    real_retire = rig.adapter.retire_prior_version_occurrences

    def crash_retire(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected crash after storing the sentence-wide row")

    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", crash_retire)
    llm = _CountingLlm(_plan(_obs(_TEXT)))
    _run(rig, llm, version=_NEW)
    monkeypatch.setattr(rig.adapter, "retire_prior_version_occurrences", real_retire)

    live_before = _live(rig, turn)
    assert sorted(version for _, version in live_before) == [_OLD, _OLD, _NEW]
    new_id = next(aid for aid, version in live_before if version == _NEW)

    _erase_mark(rig, scalar_id, turn)
    next_llm = _CountingLlm()
    result = _run(rig, next_llm, version=_NEW)

    assert next_llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == sorted([(old_gym, _OLD), (old_swim, _OLD)])
    assert _is_current(rig, old_gym) and _is_current(rig, old_swim)
    assert not _is_current(rig, new_id)
    assert _superseded(rig, new_id)
    assert _total_count(rig, subject) == 2


# --------------------------------------------------------------------------- 4b. newer reading wins
def _match_rig(rig: _Rig) -> None:
    rig.adapter = MemoryGraphAdapter(
        neo4j=rig.repo, counting_enabled=True, counting_match_enabled=True
    )


def _decide(rig: _Rig, assertion_id: str, status: str) -> None:
    rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) "
        "SET a.count_status = $s, a.count_family = 'gym visit', a.count_attempts = 3",
        params={"a": assertion_id, "s": status},
    )


def test_a_counted_new_row_beats_an_old_row_left_uncertain(rig: _Rig) -> None:
    _match_rig(rig)
    subject = _subject(rig)
    turn = _turn(rig)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD + "+m")
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW + "+m")
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _decide(rig, old_id, "uncertain")
    _decide(rig, new_id, "counted")
    _erase_mark(rig, scalar_id, turn)
    _rebuild_view(rig, subject)
    assert _total_count(rig, subject) == 1

    assert _resolve_direct(rig, match=True) == set()

    assert _live(rig, turn) == [(new_id, _NEW + "+m")]
    assert _superseded(rig, old_id)
    assert _total_count(rig, subject) == 1


def test_three_new_rows_beat_one_old_sentence_wide_row(rig: _Rig) -> None:
    _match_rig(rig)
    subject = _subject(rig)
    turn = _turn(rig)
    old_id = _occurrence(rig, turn, subject, _TEXT, version=_OLD)
    new = [_occurrence(rig, turn, subject, q, version=_NEW + "+m") for q in (_Q_A, _Q_D, _Q_E)]
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _erase_mark(rig, scalar_id, turn)

    assert _resolve_direct(rig, match=True) == set()

    assert _live(rig, turn) == sorted((aid, _NEW + "+m") for aid in new)
    assert _superseded(rig, old_id)


# --------------------------------------------------------------------------- 5. non-overlapping
def test_non_overlapping_versions_leave_rows_and_watermark_untouched(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_E, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")

    _erase_mark(rig, scalar_id, turn)
    _seed_watermark(rig)
    _rebuild_view(rig, subject)
    before = _watermark(rig)
    count_before = _total_count(rig, subject)
    assert count_before == 1

    llm = _CountingLlm()
    result = _run(rig, llm, version=_NEW, call_budget=0)

    assert llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == sorted([(old_id, _OLD), (new_id, _NEW)])
    assert _is_current(rig, old_id) and _is_current(rig, new_id)
    assert not _superseded(rig, old_id) and not _superseded(rig, new_id)
    assert _total_count(rig, subject) == count_before
    assert _watermark(rig) == before


# --------------------------------------------------------------------------- 6. untouched cases
def test_same_version_overlaps_on_marked_turn_are_untouched(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    first = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    second = _occurrence(rig, turn, subject, _Q_B, version=_OLD)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, first, "2020-01-01T00:00:00+00:00")
    _age(rig, second, "2021-01-01T00:00:00+00:00")

    _erase_mark(rig, scalar_id, turn)
    _seed_watermark(rig)
    _rebuild_view(rig, subject)
    before = _watermark(rig)
    count_before = _total_count(rig, subject)

    failed = _resolve_direct(rig)

    assert failed == set()
    assert _live(rig, turn) == sorted([(first, _OLD), (second, _OLD)])
    assert _is_current(rig, first) and _is_current(rig, second)
    assert not _superseded(rig, first) and not _superseded(rig, second)
    assert _total_count(rig, subject) == count_before
    assert _watermark(rig) == before


def test_mixed_version_overlaps_on_unmarked_turn_are_untouched(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")

    _seed_watermark(rig)
    _rebuild_view(rig, subject)
    before = _watermark(rig)
    count_before = _total_count(rig, subject)

    failed = _resolve_direct(rig)

    assert failed == set()
    assert _live(rig, turn) == sorted([(old_id, _OLD), (new_id, _NEW)])
    assert _is_current(rig, old_id) and _is_current(rig, new_id)
    assert not _superseded(rig, old_id) and not _superseded(rig, new_id)
    assert _total_count(rig, subject) == count_before
    assert _watermark(rig) == before


# --------------------------------------------------------------------------- 7. fence taken over
def test_watermark_taken_over_between_read_and_write_retires_nothing(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")

    _erase_mark(rig, scalar_id, turn)
    _rebuild_view(rig, subject)
    count_before = _view_count(rig, subject, "gym_visit_count")
    rows = rig.adapter.overlapping_version_occurrences([rig.ns])
    pairs = counting_consolidation._overlap_losers(rows, match=False).get(rig.ns, [])
    assert pairs == [(new_id, old_id)]

    # The erase deleted the watermark: run A's claim creates it, and run B's takeover advances the
    # epoch while the incarnation (the fence's other half) stays the same.
    claim_a = rig.adapter.claim_counting_namespace(
        rig.ns, run_id="run-a", lease_seconds=600, now=datetime.now(UTC).isoformat()
    )
    assert claim_a is not None
    rig.adapter.release_counting_claim(
        rig.ns, run_id="run-a", incarnation=str(claim_a["incarnation"])
    )
    claim_b = rig.adapter.claim_counting_namespace(
        rig.ns, run_id="run-b", lease_seconds=600, now=datetime.now(UTC).isoformat()
    )
    assert claim_b is not None
    assert str(claim_b["incarnation"]) == str(claim_a["incarnation"])
    assert int(claim_b["epoch"]) > int(claim_a["epoch"])

    with pytest.raises(CountingFenceLost):
        rig.adapter.retire_overlapping_version_occurrences(
            rig.ns,
            pairs,
            run_id="run-a",
            incarnation=str(claim_a["incarnation"]),
            epoch=int(claim_a["epoch"]),
        )

    assert _live(rig, turn) == sorted([(old_id, _OLD), (new_id, _NEW)])
    assert _is_current(rig, old_id) and _is_current(rig, new_id)
    assert not _superseded(rig, old_id) and not _superseded(rig, new_id)
    assert _view_count(rig, subject, "gym_visit_count") == count_before
    rig.adapter.release_counting_claim(
        rig.ns, run_id="run-b", incarnation=str(claim_b["incarnation"])
    )


# --------------------------------------------------------------------------- 8. winner erased
def test_winner_erased_between_read_and_write_keeps_the_loser_live(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")

    _erase_mark(rig, scalar_id, turn)
    rows = rig.adapter.overlapping_version_occurrences([rig.ns])
    pairs = counting_consolidation._overlap_losers(rows, match=False).get(rig.ns, [])
    assert pairs == [(new_id, old_id)]

    outcome = rig.coord.erase_memory(old_id)
    assert outcome["reason"] == ERASED
    _rebuild_view(rig, subject)
    count_before = _view_count(rig, subject, "gym_visit_count")

    # The winner's erase deleted the watermark again, so the claim is taken after it.
    claim = rig.adapter.claim_counting_namespace(
        rig.ns,
        run_id="run-erased-winner",
        lease_seconds=600,
        now=datetime.now(UTC).isoformat(),
    )
    assert claim is not None
    subjects = rig.adapter.retire_overlapping_version_occurrences(
        rig.ns,
        pairs,
        run_id="run-erased-winner",
        incarnation=str(claim["incarnation"]),
        epoch=int(claim["epoch"]),
    )
    rig.adapter.release_counting_claim(
        rig.ns, run_id="run-erased-winner", incarnation=str(claim["incarnation"])
    )

    assert subjects == []
    assert _live(rig, turn) == [(new_id, _NEW)]
    assert _is_current(rig, new_id)
    assert not _superseded(rig, new_id)
    assert _view_count(rig, subject, "gym_visit_count") == count_before


# --------------------------------------------------------------------------- 8b. loser gone
def test_loser_erased_between_read_and_write_retires_nothing(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _erase_mark(rig, scalar_id, turn)
    assert rig.coord.erase_memory(new_id)["reason"] == ERASED

    claim = rig.adapter.claim_counting_namespace(
        rig.ns, run_id="run-gone", lease_seconds=600, now=datetime.now(UTC).isoformat()
    )
    assert claim is not None
    subjects = rig.adapter.retire_overlapping_version_occurrences(
        rig.ns,
        [(new_id, old_id)],
        run_id="run-gone",
        incarnation=str(claim["incarnation"]),
        epoch=int(claim["epoch"]),
    )
    rig.adapter.release_counting_claim(
        rig.ns, run_id="run-gone", incarnation=str(claim["incarnation"])
    )

    assert subjects == []
    assert _live(rig, turn) == [(old_id, _OLD)]
    assert _is_current(rig, old_id) and not _superseded(rig, old_id)


# --------------------------------------------------------------------------- 8c. decision writes
@pytest.mark.parametrize("case", ["lost_fence", "rows_gone"])
def test_decision_and_swap_writes_refuse_a_lost_fence_or_a_missing_row(
    rig: _Rig, case: str
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    first = _occurrence(rig, turn, subject, _Q_A, version=_NEW)
    second = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    if case == "rows_gone":
        first, second = "gone-1", "gone-2"
    claim = rig.adapter.claim_counting_namespace(
        rig.ns, run_id="run-dec", lease_seconds=600, now=datetime.now(UTC).isoformat()
    )
    assert claim is not None
    base = {"family": "gym visit", "vote": "3/3", "reason": "test"}
    out = rig.adapter.record_count_decisions(
        rig.ns,
        [{"assertion_id": first, "status": "counted", **base}],
        perceiver_version=_NEW,
        run_id="run-dec",
        incarnation=claim["incarnation"],
        epoch=int(claim["epoch"]) - (1 if case == "lost_fence" else 0),
        swaps=[{"candidate_id": first, "target_id": second, "status": "repeat", **base}],
    )
    rig.adapter.release_counting_claim(
        rig.ns, run_id="run-dec", incarnation=str(claim["incarnation"])
    )

    assert out == {"fence_ok": case == "rows_gone", "written": 0, "swapped": 0}
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion) WHERE a.episode_uuid = $t RETURN a.count_status AS status",
        params={"t": turn},
    )
    assert [r["status"] for r in rows] == [None, None]


# --------------------------------------------------------------------------- 9a. second pass
def test_second_resolve_pass_writes_nothing(rig: _Rig) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")

    _erase_mark(rig, scalar_id, turn)
    assert _resolve_direct(rig) == set()

    assert _live(rig, turn) == [(old_id, _OLD)]
    assert _is_current(rig, old_id) and not _superseded(rig, old_id)
    assert not _is_current(rig, new_id)
    assert _superseded(rig, new_id)
    assert _view_count(rig, subject, "gym_visit_count") == 1

    loser_rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) RETURN a.expired_at AS expired_at",
        params={"a": new_id},
    )
    assert loser_rows and loser_rows[0]["expired_at"] is not None
    expired_before = loser_rows[0]["expired_at"]
    watermark_before = _watermark(rig)
    assert watermark_before is not None

    # Nothing is left to retire, so the second pass takes no claim either: the epoch cannot move.
    assert _resolve_direct(rig) == set()

    loser_rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) RETURN a.expired_at AS expired_at",
        params={"a": new_id},
    )
    assert loser_rows and loser_rows[0]["expired_at"] == expired_before
    assert _watermark(rig) == watermark_before
    assert _live(rig, turn) == [(old_id, _OLD)]
    assert _superseded(rig, new_id)
    assert _view_count(rig, subject, "gym_visit_count") == 1


# --------------------------------------------------------------------------- 9b. failed rebuild
def test_failed_overlapping_rebuild_stays_owed_and_the_next_pass_rebuilds_it(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")
    _erase_mark(rig, scalar_id, turn)

    real_service = rig.adapter.scalar_state_service

    class _RefusingService:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def rebuild_scalar_state(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("injected rebuild failure")

    monkeypatch.setattr(
        rig.adapter,
        "scalar_state_service",
        lambda *a, **k: _RefusingService(real_service(*a, **k)),
    )

    first = _CountingLlm()
    _run(rig, first, version=_NEW)

    assert first.calls == 0
    assert _live(rig, turn) == [(old_id, _OLD)]
    assert not _is_current(rig, new_id)
    assert _superseded(rig, new_id)
    owed = rig.repo.execute(
        "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) "
        "RETURN coalesce(w.rebuild_subjects, []) AS subjects",
        params={"ns": rig.ns},
    )
    assert owed and [str(s) for s in owed[0]["subjects"]] == [subject]

    monkeypatch.undo()
    second = _CountingLlm()
    _run(rig, second, version=_NEW)

    assert second.calls == 0
    assert _view_count(rig, subject, "gym_visit_count") == 1
    owed = rig.repo.execute(
        "MATCH (w:CountingConsolidationWatermark {group_id: $ns}) "
        "RETURN coalesce(w.rebuild_subjects, []) AS subjects",
        params={"ns": rig.ns},
    )
    assert owed and [str(s) for s in owed[0]["subjects"]] == []


# --------------------------------------------------------------------------- 10. namespaces listed
def test_only_the_listed_namespace_is_resolved(rig: _Rig) -> None:
    first_ns = rig.ns
    subject = _subject(rig)
    turn = _turn(rig)
    _scalar_cursor(rig, turn)
    old_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    new_id = _occurrence(rig, turn, subject, _Q_B, version=_NEW)
    scalar_id = _scalar_claim(rig, turn, subject)
    _age(rig, old_id, "2020-01-01T00:00:00+00:00")
    _age(rig, new_id, "2021-01-01T00:00:00+00:00")
    _erase_mark(rig, scalar_id, turn)

    # A second namespace with the same graph state, reached by moving rig.ns for its setup.
    rig.ns = f"caerase-{uuidlib.uuid4().hex[:10]}"
    try:
        other_subject = _subject(rig)
        other_turn = _turn(rig)
        _scalar_cursor(rig, other_turn)
        other_old = _occurrence(rig, other_turn, other_subject, _Q_A, version=_OLD)
        other_new = _occurrence(rig, other_turn, other_subject, _Q_B, version=_NEW)
        other_scalar = _scalar_claim(rig, other_turn, other_subject)
        _age(rig, other_old, "2020-01-01T00:00:00+00:00")
        _age(rig, other_new, "2021-01-01T00:00:00+00:00")
        _erase_mark(rig, other_scalar, other_turn)
        _seed_watermark(rig)
        other_watermark = _watermark(rig)
        assert other_watermark is not None
        other_ns = rig.ns
    finally:
        rig.ns = first_ns

    llm = _CountingLlm()
    result = _run(rig, llm, version=_NEW)

    assert llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _live(rig, turn) == [(old_id, _OLD)]
    assert _is_current(rig, old_id) and not _superseded(rig, old_id)
    assert not _is_current(rig, new_id)
    assert _superseded(rig, new_id)
    assert _view_count(rig, subject, "gym_visit_count") == 1

    rig.ns = other_ns
    try:
        assert _live(rig, other_turn) == sorted([(other_old, _OLD), (other_new, _NEW)])
        assert _is_current(rig, other_old) and _is_current(rig, other_new)
        assert not _superseded(rig, other_old) and not _superseded(rig, other_new)
        assert _watermark(rig) == other_watermark
    finally:
        rig.ns = first_ns


_PAST = "2000-01-01T00:00:00+00:00"


class _DecideLlm:
    """A scripted decide-step LLM; every sample returns the same raw response."""

    def __init__(self, response: str = "[]") -> None:
        self.response = response
        self.calls = 0

    def __call__(self, system: str, user: str) -> str:
        self.calls += 1
        return self.response


@pytest.fixture
def match_rig(rig: _Rig) -> _Rig:
    native_dates = rig.time != "{}"
    rig.adapter = MemoryGraphAdapter(
        neo4j=rig.repo, counting_enabled=True, counting_match_enabled=True
    )
    if native_dates:
        rig.adapter.bootstrap_phase_one()
        rig.adapter.activate_scalar_state()
    rig.coord.graph_adapter = rig.adapter
    return rig


def _run_match(rig: _Rig, llm: Any, *, version: str = _NEW) -> dict[str, Any]:
    return run_counting_consolidation(
        rig.adapter,
        namespaces=[rig.ns],
        counting_llm=llm,
        build_episodes=lambda rows: [
            SimpleNamespace(uuid=str(row["uuid"]), content=str(row["content"]))
            for row in rows
        ],
        k=1,
        threshold=1.0,
        call_budget=None,
        embed=None,
        config=CountingConsolidationConfig(
            perceiver_version=version,
            scalar_perceiver_version=_SCALAR_PV,
            extract_v2=False,
            match=True,
            batch_size=500,
            lease_seconds=600,
            max_namespaces=200,
        ),
    )


def _stage_decision(
    rig: _Rig,
    assertion_id: str,
    *,
    status: str,
    attempts: int,
    target: str = "",
    decided_at: str | None = None,
) -> None:
    assignments = [
        "a.count_status = $status",
        "a.count_attempts = $attempts",
        "a.count_target_id = $target",
    ]
    params: dict[str, Any] = {
        "a": assertion_id,
        "status": status,
        "attempts": attempts,
        "target": target or None,
    }
    if decided_at is not None:
        assignments.append(f"a.count_decided_at = {rig.time.format('$at')}")
        params["at"] = decided_at
    rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) SET " + ", ".join(assignments),
        params=params,
    )


def _decision_row(rig: _Rig, assertion_id: str) -> dict[str, Any]:
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) "
        "RETURN coalesce(a.count_status, '') AS status, "
        "coalesce(a.count_attempts, 0) AS attempts, "
        "coalesce(a.count_target_id, '') AS target",
        params={"a": assertion_id},
    )
    return dict(rows[0]) if rows else {}


def _cool_decided(rig: _Rig, assertion_id: str) -> None:
    rig.repo.execute(
        f"MATCH (a:TypedAssertion {{assertion_id: $a}}) "
        f"SET a.count_decided_at = {rig.time.format('$at')}",
        params={"a": assertion_id, "at": _PAST},
    )


# --------------------------------------------------------------------------- 11. match re-decide
@pytest.mark.parametrize("status", ["repeat", "uncertain"])
def test_old_match_row_on_a_marked_turn_is_redecided_to_the_attempt_cap(
    match_rig: _Rig, status: str
) -> None:
    rig = match_rig
    subject = _subject(rig)
    turn = _turn(rig)
    candidate = _occurrence(rig, turn, subject, _Q_A, version=_OLD + "+m")
    scalar_id = _scalar_claim(rig, turn, subject)

    anchor_turn = _turn(rig, _TEXT + " anchor")
    anchor = _occurrence(rig, anchor_turn, subject, _Q_B, version=_NEW + "+m")
    _stage_decision(rig, anchor, status="counted", attempts=1)

    target = ""
    if status == "repeat":
        target_turn = _turn(rig, _TEXT + " target")
        target = _occurrence(rig, target_turn, subject, _Q_C, version=_NEW + "+m")
        _stage_decision(rig, target, status="counted", attempts=1)
        assert rig.coord.erase_memory(target)["reason"] == ERASED

    _stage_decision(
        rig, candidate, status=status, attempts=1, target=target, decided_at=_PAST
    )
    _erase_mark(rig, scalar_id, turn)

    first = _DecideLlm()
    _run_match(rig, first, version=_NEW)
    assert first.calls == DECIDE_K
    assert int(_decision_row(rig, candidate)["attempts"]) == 2

    while int(_decision_row(rig, candidate)["attempts"]) < MAX_DECIDE_ATTEMPTS:
        _cool_decided(rig, candidate)
        more = _DecideLlm()
        _run_match(rig, more, version=_NEW)
        assert more.calls == DECIDE_K

    assert int(_decision_row(rig, candidate)["attempts"]) == MAX_DECIDE_ATTEMPTS
    _cool_decided(rig, candidate)
    capped = _DecideLlm()
    _run_match(rig, capped, version=_NEW)
    assert capped.calls == 0
    assert int(_decision_row(rig, candidate)["attempts"]) == MAX_DECIDE_ATTEMPTS


# --------------------------------------------------------------------------- 12. pre-match row
def test_pre_match_undecided_row_on_a_marked_turn_stays_counted(
    match_rig: _Rig,
) -> None:
    rig = match_rig
    subject = _subject(rig)
    turn = _turn(rig)
    row_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD)
    scalar_id = _scalar_claim(rig, turn, subject)
    _erase_mark(rig, scalar_id, turn)

    state = rig.adapter.scalar_state_service(count_match=True)
    assert state.rebuild_scalar_state(subject, namespace=rig.ns).get("complete") is True
    assert _total_count(rig, subject) == 1

    llm = _DecideLlm()
    result = _run_match(rig, llm, version=_NEW)

    assert llm.calls == 0
    assert result["counting_llm_calls"] == 0
    assert _decision_row(rig, row_id)["status"] == ""
    assert _total_count(rig, subject) == 1


# --------------------------------------------------------------------------- 13. unmarked turn
def test_old_match_row_on_an_unmarked_turn_is_not_decidable(match_rig: _Rig) -> None:
    rig = match_rig
    subject = _subject(rig)
    turn = _turn(rig)
    row_id = _occurrence(rig, turn, subject, _Q_A, version=_OLD + "+m")
    _stage_decision(rig, row_id, status="uncertain", attempts=1, decided_at=_PAST)
    assert row_id in [aid for aid, _ in _live(rig, turn)]

    perceiver_version = _NEW + "+m"
    undecided = rig.adapter.undecided_count_occurrences(
        rig.ns, perceiver_version=perceiver_version, limit=10
    )
    redecide = rig.adapter.redecide_count_occurrences(
        rig.ns,
        perceiver_version=perceiver_version,
        max_attempts=MAX_DECIDE_ATTEMPTS,
        limit=10,
        exclude_run_id="next-run",
        cooldown_s=REDECIDE_COOLDOWN_S,
    )
    assert row_id not in [str(r["assertion_id"]) for r in undecided + redecide]
    assert rig.ns not in rig.adapter.pending_decision_namespaces(
        perceiver_version=perceiver_version,
        max_attempts=MAX_DECIDE_ATTEMPTS,
        limit=100000,
        cooldown_s=REDECIDE_COOLDOWN_S,
    )
