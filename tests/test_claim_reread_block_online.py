"""Evidence erasure marks its source messages so claims are never read from them again.

Both engines; Neo4j through ``test_neo4j_repo`` and FalkorDBLite through a per-test repository.
The real adapter, coordinator, record path, readers, retirements and replay are exercised.
"""

from __future__ import annotations

import sqlite3
import uuid as uuidlib
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion, perceiver_rank
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_result import read_erasure_result
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp.tools.ingest.delete_memory import describe_erase
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.graphiti_replay import carry_verbatim
from menhir.services.typed_scalar_service import TypedScalarPerceptionService
from tests._erasure_canary import find_markers, graph_records, sqlite_hits
from tests._falkor_indexes import build_installed_indexes
from tests.erasure_retry_claim import claim_for_retry

pytestmark = [pytest.mark.online]

_VERSION = "v1"
_VALID_AT = "2026-07-20T00:00:00+00:00"


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path, *, native_dates: bool) -> None:
        self.repo = repo
        self.time = "datetime({})" if native_dates else "{}"
        self.ns = f"claim-{uuidlib.uuid4().hex[:10]}"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.db = tmp_path / "claim-reread.db"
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

    repo = FalkorLiteRepository(tmp_path / "claim-reread.rdb", database="menhir_claim_reread_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path, native_dates=False)
    finally:
        repo.close(force=True)


def _ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
        timespec="microseconds"
    )

def _entity(rig: _Rig, name: str = "my coins", *, uuid_value: str | None = None) -> str:
    uid = uuid_value or str(uuidlib.uuid4())
    rig.repo.execute(
        "CREATE (:Entity {uuid: $u, name: $n, namespace: $ns, group_id: $ns})",
        params={"u": uid, "n": name, "ns": rig.ns},
    )
    return uid


def _turn(rig: _Rig, text: str, *, key: str | None = None) -> str:
    kwargs: dict[str, Any] = {"text": text, "role": "user", "namespace": rig.ns}
    if key is not None:
        kwargs["turn_key"] = key
    return str(rig.adapter.record_turn_evidence(**kwargs)["turn_id"])


def _claim(
    anchor: str,
    subject: str,
    namespace: str,
    *,
    span: tuple[int, int] = (0, 10),
    attribute: str = "owned",
    unit: str = "",
    value: Any = 37,
    version: str = _VERSION,
    tier: str = "user",
    ordinal: int = 0,
    operation: str = "absolute",
    stated_span: str | None = None,
    display: str = "my coins",
    importance: str = "",
    count_object: str = "",
) -> TypedAssertion:
    extra: dict[str, Any] = {}
    if operation == "occurrence":
        extra["importance"] = importance or "tracked"
        extra["count_object"] = count_object or "coins"
    return TypedAssertion(
        subject_uuid=subject,
        subject_display=display,
        attribute=attribute,
        scope="",
        value_kind="count",
        unit=unit,
        operation=operation,
        value=value,
        stated_span=stated_span or f"I own {value} coins",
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


def _record(rig: _Rig, anchor: str, subject: str, **kwargs: Any) -> dict[str, Any]:
    read_epoch = kwargs.pop("read_epoch", None)
    if read_epoch is None:
        read_epoch = int(rig.adapter.read_gate_fence(rig.ns).epoch)
    return dict(
        rig.adapter.record_typed_assertion(
            _claim(anchor, subject, rig.ns, **kwargs), read_epoch=read_epoch
        )
    )


def _props(rig: _Rig, label: str, key: str, value: str) -> dict[str, Any]:
    rows = rig.repo.execute(
        f"MATCH (n:{label} {{{key}: $v}}) RETURN properties(n) AS p",
        params={"v": value},
    )
    return dict(rows[0]["p"]) if rows else {}


def _turn_props(rig: _Rig, turn_id: str) -> dict[str, Any]:
    return _props(rig, "TurnEvidence", "turn_id", turn_id)


def _episode_props(rig: _Rig, episode_uuid: str) -> dict[str, Any]:
    return _props(rig, "Episodic", "uuid", episode_uuid)


def _assertion_props(rig: _Rig, assertion_id: str) -> dict[str, Any]:
    return _props(rig, "TypedAssertion", "assertion_id", assertion_id)


def _assertion_exists(rig: _Rig, assertion_id: str) -> bool:
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $a}) RETURN count(a) AS c",
        params={"a": assertion_id},
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _is_current(rig: _Rig, assertion_id: str) -> bool:
    rows = rig.repo.execute(
        "MATCH (:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion {assertion_id: $a}) "
        "RETURN count(a) AS c",
        params={"a": assertion_id},
    )
    return bool(rows and int(rows[0]["c"]) > 0)


def _reset_cursors(rig: _Rig) -> None:
    rig.repo.execute(
        "MATCH (w) WHERE w:ConsolidationWatermark OR w:ScalarConsolidationWatermark "
        "OR w:CountingConsolidationWatermark DETACH DELETE w"
    )


def _turn_recorded_at(rig: _Rig, turn_id: str) -> str:
    rows = rig.repo.execute(
        "MATCH (t:TurnEvidence {turn_id: $t}) RETURN toString(t.recorded_at) AS at",
        params={"t": turn_id},
    )
    return str(rows[0]["at"]) if rows and rows[0].get("at") is not None else ""


def _assert_readers_skip_marked_message(rig: _Rig, message_id: str) -> None:
    _reset_cursors(rig)
    evidence = build_graph_backend(rig.repo).turn_evidence()
    loaded = evidence.load_user_evidence(rig.ns, limit=100)
    assert message_id not in {str(row["uuid"]) for row in loaded}
    assert rig.ns not in evidence.list_dirty_evidence_namespaces(limit=100)
    assert rig.ns not in evidence.list_scalar_dirty_evidence_namespaces(
        perceiver_version=_VERSION, limit=100
    )
    scalar_page = evidence.load_next_scalar_evidence_batch(
        rig.ns, perceiver_version=_VERSION, limit=100
    )
    assert message_id not in {str(row["uuid"]) for row in scalar_page}
    recorded_at = _turn_recorded_at(rig, message_id)
    assert recorded_at
    rig.adapter.advance_scalar_cursor(
        rig.ns,
        cursor_at=recorded_at,
        cursor_uuid="zzzz",
        perceiver_version=_VERSION,
        at=datetime.now(timezone.utc).isoformat(),
    )
    assert rig.ns not in evidence.list_counting_dirty_evidence_namespaces(
        perceiver_version=_VERSION, scalar_perceiver_version=_VERSION, limit=100
    )
    counting_page = evidence.load_next_counting_evidence_batch(
        rig.ns, perceiver_version=_VERSION, scalar_perceiver_version=_VERSION, limit=100
    )
    assert message_id not in {str(row["uuid"]) for row in counting_page}


def _seed_revision(rig: _Rig, node_uuid: str, value: str) -> None:
    with closing(sqlite3.connect(rig.db)) as conn, conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", value, value, "test"),
        )


def test_erased_claim_hides_its_message_and_keeps_the_other_claim(rig: _Rig) -> None:
    subject = _entity(rig)
    text = "The source message body stays"
    turn = _turn(rig, text)
    erased = _record(rig, turn, subject, span=(0, 10), value=37)
    other = _record(rig, turn, subject, span=(20, 30), attribute="held", value=3)

    result = rig.adapter.delete_memory_detailed(erased["assertion_id"])

    assert result["touched"] is True
    assert set(result["reread_blocked_sources"]) == {turn}
    assert result.get("sibling_assertion_uuids") == []
    assert _turn_props(rig, turn).get("claim_reread_blocked") is True
    assert _turn_props(rig, turn).get("text") == text
    assert _is_current(rig, other["assertion_id"])
    assert not _assertion_exists(rig, erased["assertion_id"])

    _assert_readers_skip_marked_message(rig, turn)


def test_newer_perceiver_version_is_erased_with_its_message(rig: _Rig) -> None:
    subject = _entity(rig)
    text = "I own 37 coins, then I own 40 coins"
    turn = _turn(rig, text)
    old = _record(rig, turn, subject, span=(0, 12), value=37, version="v1")
    newer = _record(rig, turn, subject, span=(0, 12), value=40, version="v2")
    other = _record(rig, turn, subject, span=(20, 30), attribute="held", value=3)
    assert _is_current(rig, newer["assertion_id"])

    result = rig.adapter.delete_memory_detailed(old["assertion_id"])

    assert set(result["reread_blocked_sources"]) == {turn}
    assert set(result["sibling_assertion_uuids"]) == {newer["assertion_id"]}
    assert not _assertion_exists(rig, old["assertion_id"])
    assert not _assertion_exists(rig, newer["assertion_id"])
    assert _is_current(rig, other["assertion_id"])
    assert _turn_props(rig, turn).get("text") == text
    assert _turn_props(rig, turn).get("claim_reread_blocked") is True

    _assert_readers_skip_marked_message(rig, turn)


@pytest.mark.parametrize("lane", ["scalar", "counting"])
def test_page_record_after_erase_is_refused_and_survivor_stays_current(
    rig: _Rig, lane: str
) -> None:
    subject = _entity(rig)
    turn = _turn(rig, "I own 37 coins and count 3 visits")
    if lane == "scalar":
        survivor = _record(
            rig, turn, subject, span=(0, 10), value=37, tier="agent", ordinal=0
        )
        erased = _record(rig, turn, subject, span=(20, 30), attribute="held", value=5)
    else:
        survivor = _record(
            rig, turn, subject, span=(0, 10), attribute="visits", value=3,
            ordinal=1, operation="occurrence", tier="user",
        )
        erased = _record(
            rig, turn, subject, span=(20, 30), attribute="visits", value=1,
            ordinal=1, operation="occurrence", tier="user",
        )

    page_epoch = int(rig.adapter.read_gate_fence(rig.ns).epoch)  # page read before the erase
    result = rig.adapter.delete_memory_detailed(erased["assertion_id"])
    assert turn in result["reread_blocked_sources"]

    with pytest.raises(CopyFenced):
        if lane == "scalar":
            _record(
                rig, turn, subject, span=(40, 50), attribute="mood", value=1,
                read_epoch=page_epoch,
            )
        else:
            _record(
                rig, turn, subject, span=(40, 50), attribute="visits", value=2,
                ordinal=1, operation="occurrence", tier="user", read_epoch=page_epoch,
            )

    if lane == "scalar":
        retired = rig.adapter.retire_scalar_prior_version(
            rig.ns, [turn], perceiver_rank=perceiver_rank("v2"), perceiver_version="v2"
        )
    else:
        rig.repo.execute(
            "MERGE (w:CountingConsolidationWatermark {group_id: $ns}) "
            "SET w.owner = $run, w.incarnation = $inc, w.epoch = $epoch",
            params={"ns": rig.ns, "run": "run-1", "inc": "inc-1", "epoch": 1},
        )
        subjects = rig.adapter.retire_prior_version_occurrences(
            rig.ns, [turn], perceiver_version="v2",
            run_id="run-1", incarnation="inc-1", epoch=1,
        )
        retired = {"retired": len(subjects), "subjects": subjects}

    assert retired["retired"] == 0
    assert survivor["assertion_id"] not in retired["subjects"]
    assert _is_current(rig, survivor["assertion_id"])
    assert not _assertion_props(rig, survivor["assertion_id"]).get("superseded")


def test_erasing_old_version_removes_all_versions_head_and_canaries(rig: _Rig) -> None:
    canary = f"CANARY{uuidlib.uuid4().hex}"
    subject = _entity(rig)
    turn = _turn(rig, "The source message body stays")
    old = _record(
        rig, turn, subject, span=(0, 10), attribute=f"owned-{canary}", value=37,
        version="v1", display=canary, stated_span=f"{canary} I own 37 coins",
    )
    newer = _record(
        rig, turn, subject, span=(0, 10), attribute="held", unit=canary, value=40,
        version="v2", display=canary, stated_span=f"{canary} I hold 40 coins",
    )
    head_rows = rig.repo.execute(
        "MATCH (h:TypedAssertionHead)-[:HAS_VERSION]->(a:TypedAssertion {assertion_id: $a}) "
        "RETURN h.source_key AS key LIMIT 1",
        params={"a": old["assertion_id"]},
    )
    head_key = str(head_rows[0]["key"])
    _seed_revision(rig, old["assertion_id"], canary)
    _seed_revision(rig, newer["assertion_id"], canary)

    outcome = rig.coord.erase_memory(old["assertion_id"])

    assert outcome["reason"] == ERASED
    assert turn in outcome["derived"]["reread_blocked_sources"]
    assert not _assertion_exists(rig, old["assertion_id"])
    assert not _assertion_exists(rig, newer["assertion_id"])
    heads = rig.repo.execute(
        "MATCH (h:TypedAssertionHead {source_key: $k}) RETURN count(h) AS c",
        params={"k": head_key},
    )
    assert int(heads[0]["c"]) == 0
    assert find_markers(graph_records(rig.repo), canary) == []
    assert sqlite_hits(rig.db, canary) == []


def test_entity_erase_marks_and_names_every_claim_message(rig: _Rig) -> None:
    subject = _entity(rig)
    other_subject = _entity(rig, name="a different subject")
    turns = [_turn(rig, f"claim message {i}") for i in range(3)]
    claims = [
        _record(rig, turn, subject, span=(0, 10), value=30 + i)
        for i, turn in enumerate(turns)
    ]
    untouched_turn = _turn(rig, "unrelated message")
    untouched_claim = _record(
        rig, untouched_turn, other_subject, span=(0, 10), attribute="held", value=1
    )

    result = rig.adapter.delete_memory_detailed(subject)

    assert result["touched"] is True
    assert set(result["reread_blocked_sources"]) == set(turns)
    assert set(result["sibling_assertion_uuids"]) == {
        claim["assertion_id"] for claim in claims
    }
    for turn in turns:
        assert _turn_props(rig, turn).get("claim_reread_blocked") is True
    assert _turn_props(rig, untouched_turn).get("claim_reread_blocked") is None
    assert _is_current(rig, untouched_claim["assertion_id"])


def test_entity_erase_keeps_a_claim_whose_head_current_is_another_subject(rig: _Rig) -> None:
    turn = _turn(rig, "I own 37 coins")
    old_subject = str(uuidlib.uuid4())
    old = _record(
        rig, turn, old_subject, span=(0, 10), value=37, version="v1"
    )
    assert _assertion_props(rig, old["assertion_id"]).get("binding_pending") is True
    _entity(rig, name="old owner", uuid_value=old_subject)
    new_subject = _entity(rig, name="new owner")
    newer = _record(
        rig, turn, new_subject, span=(0, 10), value=40, version="v2",
        display="new owner",
    )
    assert _is_current(rig, newer["assertion_id"])

    rig.adapter.delete_memory_detailed(old_subject)

    assert _assertion_exists(rig, newer["assertion_id"])
    assert _is_current(rig, newer["assertion_id"])
    assert _assertion_props(rig, newer["assertion_id"])["subject_uuid"] == new_subject


def test_episodic_grounded_claim_marks_episode_and_turn(rig: _Rig) -> None:
    subject = _entity(rig)
    episode = str(uuidlib.uuid4())
    turn = _turn(rig, "episode admission message")
    rig.repo.execute(
        "CREATE (e:Episodic {uuid: $e, namespace: $ns, group_id: $ns, "
        "processing_state: 'READY', content: 'episode body'}) "
        "WITH e MATCH (t:TurnEvidence {turn_id: $t}) CREATE (e)-[:ADMITTED_ON]->(t)",
        params={"e": episode, "ns": rig.ns, "t": turn},
    )
    claim = _record(rig, episode, subject, span=(0, 10), value=37)

    result = rig.adapter.delete_memory_detailed(claim["assertion_id"])

    assert set(result["reread_blocked_sources"]) == {episode}
    assert _episode_props(rig, episode).get("claim_reread_blocked") is True
    assert _turn_props(rig, turn).get("claim_reread_blocked") is True


def test_pending_claim_on_marked_message_can_still_be_bound(rig: _Rig) -> None:
    subject = _entity(rig)
    turn = _turn(rig, "I own 37 coins")
    advisory_subject = f"unbound:{uuidlib.uuid4()}"
    pending = _record(
        rig, turn, advisory_subject, span=(0, 10), value=37, display="my coins"
    )
    erased = _record(
        rig, turn, subject, span=(20, 30), attribute="held", value=5
    )
    assert pending["binding_pending"] is True

    result = rig.adapter.delete_memory_detailed(erased["assertion_id"])
    assert turn in result["reread_blocked_sources"]
    assert _is_current(rig, pending["assertion_id"])
    real_subject = _entity(rig, name="my coins")
    episode = str(uuidlib.uuid4())
    rig.repo.execute(
        "CREATE (e:Episodic {uuid: $e, namespace: $ns, group_id: $ns, "
        "processing_state: 'READY', content: 'projection'}) "
        "WITH e MATCH (t:TurnEvidence {turn_id: $t}), (s:Entity {uuid: $s}) "
        "CREATE (e)-[:ADMITTED_ON]->(t) CREATE (e)-[:MENTIONS]->(s)",
        params={"e": episode, "ns": rig.ns, "t": turn, "s": real_subject},
    )
    service = TypedScalarPerceptionService(
        rig.adapter, rig.adapter.scalar_state_service(), perceiver_version=_VERSION
    )

    repaired = service.repair_pending_bindings(namespaces=[rig.ns], limit=10)

    assert repaired["repaired"] == 1 and repaired["refused"] == 0
    assert _assertion_props(rig, pending["assertion_id"])["subject_uuid"] == real_subject
    assert _assertion_props(rig, pending["assertion_id"]).get("binding_pending") is False
    assert _turn_props(rig, turn).get("claim_reread_blocked") is True


def test_new_claim_on_marked_message_is_refused_source_marked(rig: _Rig) -> None:
    subject = _entity(rig)
    turn = _turn(rig, "I own 37 coins")
    erased = _record(rig, turn, subject, span=(0, 10), value=37)
    outcome = rig.coord.erase_memory(erased["assertion_id"])
    assert turn in outcome["derived"]["reread_blocked_sources"]
    gate = rig.adapter.read_gate_fence(rig.ns)
    assert gate.epoch > 0 and gate.erasing_ops == 0  # so only the mark can refuse the write

    with pytest.raises(CopyFenced) as refused:
        rig.adapter.record_typed_assertion(
            _claim(turn, subject, rig.ns, span=(20, 30), attribute="mood", value=1),
            read_epoch=gate.epoch,
        )

    assert refused.value.reason == "source_marked"
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {episode_uuid: $t}) RETURN count(a) AS c",
        params={"t": turn},
    )
    assert int(rows[0]["c"]) == 0


def test_namespace_is_not_dirty_after_other_messages_are_read(rig: _Rig) -> None:
    subject = _entity(rig)
    marked = _turn(rig, "the marked message")
    other = _turn(rig, "the other message")
    other_at = _ago(3600)
    marked_at = _ago(0)
    for turn_id, at in ((other, other_at), (marked, marked_at)):
        rig.repo.execute(
            f"MATCH (t:TurnEvidence {{turn_id: $t}}) "
            f"SET t.recorded_at = {rig.time.format('$at')}",
            params={"t": turn_id, "at": at},
        )
    claim = _record(rig, marked, subject, span=(0, 10), value=37)
    result = rig.adapter.delete_memory_detailed(claim["assertion_id"])
    assert marked in result["reread_blocked_sources"]
    _reset_cursors(rig)
    evidence = build_graph_backend(rig.repo).turn_evidence()
    assert rig.ns in evidence.list_dirty_evidence_namespaces(limit=100)

    rig.adapter.mark_consolidated(rig.ns, at=other_at)

    assert rig.ns not in evidence.list_dirty_evidence_namespaces(limit=100)
    loaded = {str(row["uuid"]) for row in evidence.load_user_evidence(rig.ns, limit=100)}
    assert marked not in loaded and other in loaded


def test_recording_again_and_replay_export_keep_the_mark(rig: _Rig) -> None:
    subject = _entity(rig)
    text = "I own 37 coins"
    turn = _turn(rig, text, key="repeatable-key")
    claim = _record(rig, turn, subject, span=(0, 10), value=37)
    projection = str(uuidlib.uuid4())
    episode = str(uuidlib.uuid4())
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $p, namespace: $ns, group_id: $ns, processing_state: 'READY'})",
        params={"p": projection, "ns": rig.ns},
    )
    rig.repo.execute(
        "CREATE (e:Episodic {uuid: $e, namespace: $ns, group_id: $ns, content: $text, "
        "processing_state: 'READY', processing_substage: 'verbatim_skipped', "
        "extraction_skipped_for: $p}) "
        "WITH e MATCH (t:TurnEvidence {turn_id: $t}) CREATE (e)-[:ADMITTED_ON]->(t)",
        params={
            "e": episode, "p": projection, "ns": rig.ns, "text": text, "t": turn,
        },
    )
    result = rig.adapter.delete_memory_detailed(claim["assertion_id"])
    assert turn in result["reread_blocked_sources"]

    again = rig.adapter.record_turn_evidence(
        text=text, role="user", namespace=rig.ns, turn_key="repeatable-key"
    )
    assert again["turn_id"] == turn and again["created"] is False
    assert _turn_props(rig, turn).get("claim_reread_blocked") is True

    assert carry_verbatim(rig.repo, rig.repo, rig.ns) >= 1
    backend = build_graph_backend(rig.repo)
    admitted = backend.replay_admitted_turns(episode)
    assert any(
        row.get("turn_id") == turn and row.get("claim_reread_blocked") is True
        for row in admitted
    )
    replayed = [
        row for row in backend.replay_semantic_nodes(rig.ns)
        if row.get("node", {}).get("turn_id") == turn
    ]
    assert replayed and replayed[0]["node"].get("claim_reread_blocked") is True
    exported = [
        row for row in backend.subject_export_nodes(rig.ns)
        if row.get("properties", {}).get("turn_id") == turn
    ]
    assert exported and exported[0]["properties"].get("claim_reread_blocked") is True


def test_crash_after_graph_commit_then_retry_purges_siblings_and_keeps_message(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = f"CANARY{uuidlib.uuid4().hex}"
    subject = _entity(rig)
    turn = _turn(rig, "crash retry source message")
    old = _record(
        rig, turn, subject, span=(0, 10), value=37, version="v1",
        stated_span=f"{canary} I own 37 coins",
    )
    newer = _record(
        rig, turn, subject, span=(0, 10), value=40, version="v2",
        stated_span=f"{canary} I own 40 coins",
    )
    _seed_revision(rig, newer["assertion_id"], canary)
    real_record = rig.journal.record_graph_step_finished
    calls = {"n": 0}

    def crash_after_delete(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected crash after graph commit")
        return real_record(*args, **kwargs)

    monkeypatch.setattr(rig.journal, "record_graph_step_finished", crash_after_delete)
    with pytest.raises(RuntimeError, match="injected crash after graph commit"):
        rig.coord.erase_memory(old["assertion_id"])
    assert sqlite_hits(rig.db, canary)
    with closing(sqlite3.connect(rig.journal.db_path)) as conn:
        rows = conn.execute("SELECT op_id FROM graph_operations").fetchall()
    assert len(rows) == 1
    op_id = str(rows[0][0])

    claim_for_retry(rig.journal)
    row = rig.journal.get(op_id)
    assert row is not None
    report: dict[str, Any] = {}
    status, _diag = rig.coord.replay_prepared_row(
        row, owner_token=row["owner_token"], report=report
    )

    assert status == "REPLAYED"
    assert not sqlite_hits(rig.db, canary)
    assert find_markers(graph_records(rig.repo), canary) == []
    assert turn in report["derived"]["reread_blocked_sources"]
    saved = read_erasure_result(rig.journal.get(op_id) or {})
    assert saved is not None and turn in saved["reread_blocked_sources"]
    assert turn in describe_erase(old["assertion_id"], report)


def test_erasing_the_message_itself_marks_nothing_and_expands_nothing(rig: _Rig) -> None:
    subject = _entity(rig)
    turn = _turn(rig, "the message to erase")
    other_turn = _turn(rig, "another message")
    old = _record(rig, turn, subject, span=(0, 10), value=37, version="v1")
    newer = _record(rig, turn, subject, span=(0, 10), value=40, version="v2")
    kept = _record(
        rig, other_turn, subject, span=(0, 10), attribute="held", value=1
    )

    result = rig.adapter.delete_memory_detailed(turn)

    assert result.get("sibling_assertion_uuids") == []
    assert result.get("reread_blocked_sources") == []
    assert not _assertion_exists(rig, old["assertion_id"])
    assert not _assertion_exists(rig, newer["assertion_id"])
    assert _turn_props(rig, turn) == {}
    assert _turn_props(rig, other_turn).get("claim_reread_blocked") is None
    assert _is_current(rig, kept["assertion_id"])
    blocked = rig.repo.execute(
        "MATCH (n) WHERE coalesce(n.claim_reread_blocked, false) = true RETURN count(n) AS c"
    )
    assert int(blocked[0]["c"]) == 0
