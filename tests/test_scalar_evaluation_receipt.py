"""ADR 0011 consolidation evaluation receipt: only turns every scalar sample read in full are
stamped, in the same statement that advances the scalar cursor, and only when the setting is on.

Unit tests use the perception hooks and runner fakes; the online test runs the Cypher on the
TEST instance with fresh namespaces and turn ids.
"""

from __future__ import annotations

import os
import uuid as uuidlib
from datetime import datetime, timezone

import pytest

from menhir.infrastructure.personal_memory_queries import PersonalMemoryRepository
from menhir.infrastructure.turn_evidence_repository import (
    SCALAR_EVALUATION_RECEIPT_VERSION,
)
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)
from tests.test_counting_reversion_safety import _CLEAN, _perceive, _SeqLlm
from tests.test_prior_version_retire import _Ep, _ScalarGraph

_NOW = "2026-07-01T00:00:00+00:00"


@pytest.mark.unit
def test_perception_reports_fully_read_turns_without_deferring_the_rebuild():
    out, log, _ = _perceive(_SeqLlm(_CLEAN), report_clean_turns=True)
    assert out["clean_turns"] == ["t1", "t2"]
    assert "spans" not in out
    assert [entry for entry in log if entry[0] == "rebuild"]


@pytest.mark.unit
def test_a_truncated_sample_leaves_its_turns_out_of_the_receipt():
    out, _, _ = _perceive(_SeqLlm(_CLEAN, "not json at all"), report_clean_turns=True)
    assert out["clean_turns"] == []


@pytest.mark.unit
def test_perception_omits_clean_turns_unless_asked():
    out, _, _ = _perceive(_SeqLlm(_CLEAN))
    assert "clean_turns" not in out


class _ReceiptGraph(_ScalarGraph):
    def __init__(self) -> None:
        super().__init__(prior=[])
        self.pages = [
            [
                {"uuid": "t1", "valid_at": _NOW, "cursor_at": _NOW, "content": "turn one"},
                {"uuid": "t2", "valid_at": _NOW, "cursor_at": _NOW, "content": "turn two"},
                {"uuid": "t3", "valid_at": _NOW, "cursor_at": "", "content": "turn three"},
            ]
        ]
        self.advance_kwargs: list[dict] = []

    def advance_scalar_cursor(self, namespace, **kwargs):
        self.advance_kwargs.append(kwargs)


def _episodes(rows, *, cut: int | None = None):
    eps = []
    for row in rows:
        ep = _Ep(str(row["uuid"]))
        ep.content = f"[2026-07-01] {str(row.get('content') or '').strip()[:cut]}"
        eps.append(ep)
    return eps


def _run(
    monkeypatch, graph, *, enabled: bool, clean: list[str], cut: int | None = None
) -> list[dict]:
    import menhir.services.typed_scalar_perception as tsp

    calls: list[dict] = []

    class _Service:
        def __init__(self, *a, **k):
            pass

        def ensure_activated(self):
            pass

        def perceive_and_persist(self, episodes, llm, **kw):
            calls.append(kw)
            return {"clean_turns": clean} if kw.get("report_clean_turns") else {}

        def repair_pending_bindings(self, **_):
            return {"repaired": 0, "still_pending": 0}

    monkeypatch.setattr(tsp, "TypedScalarPerceptionService", _Service)

    class _Llm:
        calls = 0

    run_scalar_consolidation(
        graph,
        scalar_targets=["ns"],
        namespaces=None,
        counting_llm=_Llm(),
        build_episodes=lambda rows: _episodes(rows, cut=cut),
        k=3,
        threshold=2 / 3,
        call_budget=None,
        embed=None,
        config=ScalarConsolidationConfig(
            perceiver_version="v1.1",
            batch_size=10,
            evaluation_receipts_enabled=enabled,
        ),
    )
    return calls


@pytest.mark.unit
def test_runner_receipts_only_clean_advanceable_turns(monkeypatch):
    graph = _ReceiptGraph()
    calls = _run(monkeypatch, graph, enabled=True, clean=["t1", "t3"])
    assert calls[0]["report_clean_turns"] is True
    (advance,) = graph.advance_kwargs
    # t2 was not read in full; t3 has no cursor position, so the cursor never passed it.
    assert advance["evaluated"] == [{"turn_id": "t1", "recorded_at": _NOW}]


@pytest.mark.unit
def test_runner_never_receipts_a_turn_the_builder_cut(monkeypatch):
    graph = _ReceiptGraph()
    graph.pages[0][1]["content"] = "turn two " + "x" * 50
    # The builder keeps 20 characters: t1 fits whole, t2 is cut, so a clean pass over t2 read
    # only its prefix.
    _run(monkeypatch, graph, enabled=True, clean=["t1", "t2"], cut=20)
    (advance,) = graph.advance_kwargs
    assert advance["evaluated"] == [{"turn_id": "t1", "recorded_at": _NOW}]


@pytest.mark.unit
def test_whole_turn_check_rejects_a_2000_character_cut():
    from menhir.services.scalar_consolidation import _perceived_whole_turn

    row = {"uuid": "t", "content": "  " + "y" * 2500 + " "}
    cut = {"t": "[2026-07-01] " + ("y" * 2500)[:2000]}
    whole = {"t": "[2026-07-01] " + "y" * 2500}
    assert not _perceived_whole_turn(row, cut)
    assert _perceived_whole_turn(row, whole)
    assert not _perceived_whole_turn({"uuid": "t", "content": ""}, whole)


@pytest.mark.unit
def test_runner_writes_no_receipt_when_disabled(monkeypatch):
    graph = _ReceiptGraph()
    calls = _run(monkeypatch, graph, enabled=False, clean=["t1"])
    assert "report_clean_turns" not in calls[0]
    (advance,) = graph.advance_kwargs
    assert "evaluated" not in advance


class _RecNeo4j:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query, params=None):
        self.calls.append((query, params or {}))
        return []


@pytest.mark.unit
def test_receipt_rides_the_cursor_statement():
    fake = _RecNeo4j()
    repo = PersonalMemoryRepository(fake)
    repo.advance_scalar_cursor(
        "lme-a", cursor_at=_NOW, cursor_uuid="t1", perceiver_version="v1", at=_NOW
    )
    repo.advance_scalar_cursor(
        "lme-a",
        cursor_at=_NOW,
        cursor_uuid="t1",
        perceiver_version="v1",
        at=_NOW,
        evaluated=[{"turn_id": "t1", "recorded_at": _NOW}],
    )
    (plain, _), (stamped, params) = fake.calls
    assert "TurnEvidence" not in plain
    assert "w.cursor_at = CASE WHEN forward" in stamped
    assert "SET t.scalar_evaluated_perceiver_version = $pv" in stamped
    assert params["evaluation_receipt_version"] == SCALAR_EVALUATION_RECEIPT_VERSION
    assert params["evaluated"] == [{"turn_id": "t1", "recorded_at": _NOW}]


# ------------------------------------------------------------------------------- online


@pytest.fixture
def live_repo(test_neo4j_repo):
    if not os.getenv("MENHIR_TEST_NEO4J_URI"):
        pytest.skip("needs the TEST Neo4j instance")
    tag = uuidlib.uuid4().hex[:10]
    namespaces = [f"rcpt-a-{tag}", f"rcpt-b-{tag}"]
    yield test_neo4j_repo, namespaces
    test_neo4j_repo.execute(
        """
        MATCH (n) WHERE (n:TurnEvidence AND n.namespace IN $ns)
           OR (n:ScalarConsolidationWatermark AND n.group_id IN $ns)
        DETACH DELETE n
        """,
        params={"ns": namespaces},
    )


@pytest.mark.online
def test_receipt_stamps_only_the_scoped_turn_and_moves_the_cursor(live_repo):
    repo, (ns_a, ns_b) = live_repo
    at = datetime(2026, 7, 1, tzinfo=timezone.utc).isoformat()
    later = datetime(2026, 7, 2, tzinfo=timezone.utc).isoformat()
    # The same turn id in another namespace, and a same-namespace turn at another position.
    repo.execute(
        """
        UNWIND $rows AS r
        CREATE (:TurnEvidence {turn_key: r.key, turn_id: r.turn_id, namespace: r.ns,
                               recorded_at: datetime(r.at), role: 'user', declarant: 'user',
                               text: 'x'})
        """,
        params={
            "rows": [
                {"key": f"{ns_a}:t1", "turn_id": "t1", "ns": ns_a, "at": at},
                {"key": f"{ns_b}:t1", "turn_id": "t1", "ns": ns_b, "at": at},
                {"key": f"{ns_a}:t1b", "turn_id": "t1", "ns": ns_a, "at": later},
            ]
        },
    )
    PersonalMemoryRepository(repo).advance_scalar_cursor(
        ns_a,
        cursor_at=at,
        cursor_uuid="t1",
        perceiver_version="v1.1",
        at=at,
        evaluated=[{"turn_id": "t1", "recorded_at": at}],
    )
    rows = repo.execute(
        """
        MATCH (t:TurnEvidence) WHERE t.namespace IN $ns
        RETURN t.turn_key AS key, t.scalar_evaluated_perceiver_version AS pv,
               t.scalar_evaluated_receipt_version AS rv
        """,
        params={"ns": [ns_a, ns_b]},
    )
    stamped = {row["key"]: (row["pv"], row["rv"]) for row in rows}
    assert stamped == {
        f"{ns_a}:t1": ("v1.1", SCALAR_EVALUATION_RECEIPT_VERSION),
        f"{ns_b}:t1": (None, None),
        f"{ns_a}:t1b": (None, None),
    }
    (cursor,) = repo.execute(
        "MATCH (w:ScalarConsolidationWatermark {group_id: $ns}) RETURN w.cursor_uuid AS cu",
        params={"ns": ns_a},
    )
    assert cursor["cu"] == "t1"
