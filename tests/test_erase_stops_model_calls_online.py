"""An erase, or a lost claim, during a model call stops the calls still to come (#1943).

Both engines. The fakes run the erase inside a model or embedding call, so every later call would
carry text read before the erase.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.count_decide import DECIDE_K
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.counting_consolidation import (
    CountingConsolidationConfig,
    run_counting_consolidation,
)
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)
from tests._falkor_indexes import build_installed_indexes

pytestmark = pytest.mark.online

_SCALAR_PV = "sv1"
_COUNT_PV = "cv1"
_FIRST = "I went to the gym on Monday"
_SECOND = "I went to the gym on Tuesday"


@pytest.fixture(params=["neo4j", "falkor"])
def case(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SimpleNamespace]:
    falkor = request.param == "falkor"
    if falkor:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo: Any = FalkorLiteRepository(
            tmp_path / "erase-model-calls.rdb", database="menhir_erase_model_calls_test"
        )
    else:
        repo = request.getfixturevalue("test_neo4j_repo")
    try:
        if falkor:
            build_installed_indexes(repo)
        adapter = MemoryGraphAdapter(
            neo4j=repo, counting_enabled=True, counting_match_enabled=True
        )
        adapter.bootstrap_phase_one()
        adapter.activate_scalar_state()
        db = tmp_path / "erase.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        ns = f"modelcalls-{uuidlib.uuid4().hex[:10]}"
        yield SimpleNamespace(
            adapter=adapter, ns=ns, subject=str(adapter.ensure_self_entity(ns)),
            eraser=ErasureCoordinator(
                graph_adapter=adapter, journal=GraphOperationsJournal(db_path=db),
                subjects=ErasureSubjectStore(db_path=db)),
        )
    finally:
        if falkor:
            repo.close(force=True)


class _Calls:
    """A fake model or embedder: notes each text it is sent and runs ``during`` in the first call."""

    def __init__(self, answer: Callable[[str], Any], during: Callable[[], None] | None = None) -> None:
        self.answer = answer
        self.during = during
        self.sent: list[str] = []

    @property
    def calls(self) -> int:
        return len(self.sent)

    def __call__(self, *texts: str) -> Any:
        self.sent.append(texts[-1])
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return self.answer(texts[-1])


def _turn(case: SimpleNamespace, text: str) -> str:
    return str(case.adapter.record_turn_evidence(
        text=text, role="user", namespace=case.ns)["turn_id"])


def _occurrence(case: SimpleNamespace, text: str) -> str:
    """One stored gym visit that no decision covers yet."""
    rec = case.adapter.record_typed_assertion(
        TypedAssertion(
            subject_uuid=case.subject, subject_display="user", attribute="gym_visit_count",
            scope="", value_kind="count", unit="", operation="occurrence", value=1,
            stated_span=text, span_start=0, span_end=len(text), claim_ordinal=1,
            episode_uuid=_turn(case, text), valid_at="2026-07-20T00:00:00+00:00",
            learned_at="2026-07-20T00:00:00+00:00", evidence_tier="user",
            perceiver_version=_COUNT_PV + "+m", namespace=case.ns, importance="tracked",
            count_object="gym visit"),
        read_epoch=int(case.adapter.read_gate_fence(case.ns).epoch))
    assert rec["binding_pending"] is False
    return str(rec["assertion_id"])


def _erase(case: SimpleNamespace, uuid: str) -> Callable[[], None]:
    def run() -> None:
        assert case.eraser.erase_memory(uuid)["reason"] == ERASED

    return run


def _episodes(rows: list[dict[str, Any]]) -> list[Any]:
    return [SimpleNamespace(uuid=str(r["uuid"]), content=str(r["content"])) for r in rows]


def _count(case: SimpleNamespace, llm: _Calls, *, embed: _Calls | None = None,
           match: bool = True, k: int = 1) -> dict[str, Any]:
    return run_counting_consolidation(
        case.adapter, namespaces=[case.ns], counting_llm=llm, build_episodes=_episodes, k=k,
        threshold=1.0, call_budget=None, embed=embed,
        config=CountingConsolidationConfig(
            perceiver_version=_COUNT_PV, scalar_perceiver_version=_SCALAR_PV, extract_v2=False,
            match=match, batch_size=500, lease_seconds=600, max_namespaces=200,
            embed_version="ev1" if embed else None))


def _scalars(case: SimpleNamespace, llm: _Calls, *, embed: _Calls | None = None,
             k: int = 1) -> dict[str, Any]:
    return run_scalar_consolidation(
        case.adapter, scalar_targets=[case.ns], namespaces=[case.ns], counting_llm=llm,
        build_episodes=_episodes, k=k, threshold=1.0, call_budget=None, embed=embed,
        config=ScalarConsolidationConfig(
            perceiver_version=_SCALAR_PV, embed_version="ev1" if embed else None))


def _read_times(user: str) -> str:
    said = sorted(
        (spec for spec in (("wake", "07:30", "I wake at 07:30"),
                           ("sleep", "22:15", "I sleep at 22:15")) if spec[2] in user),
        key=lambda spec: user.index(spec[2]))
    return json.dumps([
        {"episode": i, "subject": "user", "attribute": attribute, "scope": "",
         "value_kind": "clock_time", "unit": "", "operation": "absolute", "value": value,
         "when": "2026-07-01", "stated_span": span}
        for i, (attribute, value, span) in enumerate(said)])


def _empty(_user: str) -> str:
    return "[]"


# ------------------------------------------------------------------ deciding what was counted
def test_an_erase_during_a_decision_call_stops_the_other_decision_calls(case: Any) -> None:
    _occurrence(case, _FIRST)
    erased = _occurrence(case, _SECOND)
    llm = _Calls(_empty, _erase(case, erased))

    result = _count(case, llm)

    assert "Tuesday" in llm.sent[0]
    assert llm.calls == 1
    assert result["counting_namespaces_erase_refused"] == 1

    # The next run decides what is left, without the erased words.
    after = _Calls(_empty)
    assert _count(case, after)["counting_namespaces_erase_refused"] == 0
    assert not any("Tuesday" in text for text in after.sent)


def test_every_decision_call_is_made_when_nothing_is_erased(case: Any) -> None:
    _occurrence(case, _FIRST)
    _occurrence(case, _SECOND)
    llm = _Calls(_empty)

    _count(case, llm)

    assert llm.calls == DECIDE_K


def test_a_claim_lost_during_a_decision_call_stops_the_other_calls(
    case: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _occurrence(case, _FIRST)
    _occurrence(case, _SECOND)

    def lose_claim() -> None:
        monkeypatch.setattr(case.adapter, "renew_counting_claim", lambda *a, **k: False)

    llm = _Calls(_empty, lose_claim)

    result = _count(case, llm)

    assert llm.calls == 1
    assert result["counting_namespaces_fenced"] == 1


def test_an_erase_during_a_key_embedding_stops_every_later_call(case: Any) -> None:
    _occurrence(case, _FIRST)
    erased = _occurrence(case, _SECOND)
    embed = _Calls(lambda _text: [0.1, 0.2], _erase(case, erased))
    llm = _Calls(_empty)

    result = _count(case, llm, embed=embed)

    assert embed.calls == 1
    assert llm.calls == 0
    assert result["counting_namespaces_erase_refused"] == 1


# ------------------------------------------------------------------ reading messages
def test_an_erase_during_a_count_reading_stops_the_other_samples(case: Any) -> None:
    erased = _turn(case, _SECOND)
    _scalars(case, _Calls(_empty))  # counting reads only what the scalar reader has finished
    llm = _Calls(_empty, _erase(case, erased))

    result = _count(case, llm, match=False, k=3)

    assert "Tuesday" in llm.sent[0]
    assert llm.calls == 1
    assert result["counting_namespaces_erase_refused"] == 1


def test_an_erase_during_a_value_reading_stops_the_other_samples(case: Any) -> None:
    erased = _turn(case, "I wake at 07:30 every day.")
    llm = _Calls(_read_times, _erase(case, erased))

    result = _scalars(case, llm, k=3)

    assert llm.calls == 1
    assert result["scalar_namespaces_erase_refused"] == 1


@pytest.mark.parametrize("during", ["model", "embedding"])
def test_an_erase_stops_the_later_claim_embeddings(case: Any, during: str) -> None:
    erased = _turn(case, "I wake at 07:30 every day.")
    _turn(case, "I sleep at 22:15 every day.")
    erase = _erase(case, erased)
    llm = _Calls(_read_times, erase if during == "model" else None)
    embed = _Calls(lambda _text: [0.1, 0.2], erase if during == "embedding" else None)

    result = _scalars(case, llm, embed=embed)

    assert embed.calls == (0 if during == "model" else 1)
    assert result["scalar_namespaces_erase_refused"] == 1
