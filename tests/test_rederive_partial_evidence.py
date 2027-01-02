"""Offline unit tests for partial-evidence handling in derived re-derive.

Fake adapter + fake LLM only; no import from other test files.
"""

from __future__ import annotations

import asyncio

import pytest

from menhir.domain.rederive_sources import (
    REDERIVE_SOURCE_CHARS,
    REDERIVE_TOTAL_CHARS,
    evidence_gap,
)
from menhir.infrastructure.llm import LLMAdapter
from menhir.services.derived_rederive import MAX_ATTEMPTS, run_derived_rederive


class FakeAdapter:
    def __init__(self, items, repairs, cas_ok=True):
        self.items = items  # (kind, uuid) -> item dict
        self.repairs = {r["repair_key"]: dict(r, status="pending", attempts=0) for r in repairs}
        self.cas_ok = cas_ok
        self.applied = []

    def namespace_erasure_epochs(self):
        return []

    def list_pending_derived_rederive(self, limit):
        return [r for r in self.repairs.values() if r["status"] == "pending"][:limit]

    def load_derived_rederive_item(self, kind, uuid, namespace=None):
        return self.items.get((kind, uuid))

    def apply_derived_rederive(self, **kw):
        self.applied.append(kw)
        if not self.cas_ok:
            return False
        self.repairs[kw["repair_key"]]["status"] = "deleted" if kw.get("delete") else "done"
        return True

    def mark_derived_rederive_status(self, repair_key, status):
        self.repairs[repair_key]["status"] = status
        return True

    def record_derived_rederive_failure(self, repair_key, error_class, max_attempts):
        r = self.repairs[repair_key]
        r["attempts"] += 1
        r["last_error"] = error_class
        if r["attempts"] >= max_attempts:
            r["status"] = "failed"
        return r["status"]


class FakeLLM:
    def __init__(self, verdict=None, exc=None):
        self.verdict = verdict
        self.exc = exc
        self.calls = 0

    async def rederive_from_sources(self, **kw):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.verdict


def _item(sources=("remaining source",), episodes=("e1",), sources_truncated=False):
    return {
        "pending": True,
        "flagged_at": "2026-11-09T00:00:00Z",
        "episodes": list(episodes),
        "text": "old fact",
        "name": "Thing",
        "sources": list(sources),
        "sources_truncated": sources_truncated,
        "fence_key": "default",
        "epoch": 0,
        "fenced": False,
    }


def _repair(kind="fact"):
    return {"repair_key": "k1", "item_kind": kind, "item_uuid": "u1", "namespace": "default"}


def _run(adapter, llm):
    return asyncio.run(run_derived_rederive(adapter, llm))


def _assert_partial(adapter, llm, gap):
    assert not adapter.applied
    assert llm.calls <= 1
    repair = adapter.repairs["k1"]
    assert repair["status"] == "pending"
    assert repair["attempts"] == 1
    assert repair["last_error"] == gap
    assert repair["attempts"] < MAX_ATTEMPTS


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_truncated_unsupported_is_partial_not_applied(kind):
    adapter = FakeAdapter(
        {(kind, "u1"): _item(sources=["a short source"], episodes=["e1"], sources_truncated=True)},
        [_repair(kind)],
    )
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert result["partial"] == 1
    assert result["rewritten"] == 0 and result["deleted"] == 0
    _assert_partial(adapter, llm, "partial_sources")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_source_over_per_source_limit_unsupported_is_partial(kind):
    adapter = FakeAdapter(
        {(kind, "u1"): _item(sources=["x" * (REDERIVE_SOURCE_CHARS + 1)], episodes=["e1"])},
        [_repair(kind)],
    )
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert result["partial"] == 1
    assert result["rewritten"] == 0 and result["deleted"] == 0
    _assert_partial(adapter, llm, "partial_sources")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_sources_over_total_limit_unsupported_is_partial(kind):
    sources = ["x" * REDERIVE_SOURCE_CHARS for _ in range(21)]
    adapter = FakeAdapter({(kind, "u1"): _item(sources=sources, episodes=["e1"])}, [_repair(kind)])
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert result["partial"] == 1
    assert result["rewritten"] == 0 and result["deleted"] == 0
    _assert_partial(adapter, llm, "partial_sources")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_cited_but_unloadable_is_sources_unavailable(kind):
    adapter = FakeAdapter({(kind, "u1"): _item(sources=[], episodes=["e1"])}, [_repair(kind)])
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert result["partial"] == 1 and llm.calls == 0
    assert not adapter.applied
    _assert_partial(adapter, llm, "sources_unavailable")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_two_cited_one_source_is_sources_unavailable(kind):
    adapter = FakeAdapter(
        {(kind, "u1"): _item(sources=["one source"], episodes=["e1", "e2"])},
        [_repair(kind)],
    )
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert result["partial"] == 1
    assert not adapter.applied
    assert llm.calls == 1
    _assert_partial(adapter, llm, "sources_unavailable")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_no_citations_left_deletes_or_blanks_without_llm(kind):
    # No citations remain: nothing was loaded for the cited episode, so the item is resolved
    # without asking the LLM.
    adapter = FakeAdapter({(kind, "u1"): _item(sources=[], episodes=())}, [_repair(kind)])
    llm = FakeLLM(("supported", "x"))
    result = _run(adapter, llm)

    assert llm.calls == 0
    assert result["partial"] == 0
    call = adapter.applied[0]
    if kind == "fact":
        assert result["deleted"] == 1
        assert call["delete"] is True
        assert call["new_text"] is None
    else:
        assert result["rewritten"] == 1
        assert call["new_text"] == ""
        assert not call.get("delete")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_complete_unsupported_deletes_or_blanks(kind):
    adapter = FakeAdapter({(kind, "u1"): _item(sources=["a short source"], episodes=["e1"])}, [_repair(kind)])
    llm = FakeLLM(("unsupported", None))
    result = _run(adapter, llm)

    assert llm.calls == 1
    assert result["partial"] == 0
    call = adapter.applied[0]
    if kind == "fact":
        assert result["deleted"] == 1
        assert call["delete"] is True
    else:
        assert result["rewritten"] == 1
        assert call["new_text"] == ""
        assert not call.get("delete")


@pytest.mark.parametrize("kind", ["fact", "entity"])
def test_truncated_supported_still_applied(kind):
    adapter = FakeAdapter(
        {(kind, "u1"): _item(sources=["a short source"], episodes=["e1"], sources_truncated=True)},
        [_repair(kind)],
    )
    llm = FakeLLM(("supported", "rewritten text"))
    result = _run(adapter, llm)

    assert llm.calls == 1
    assert result["partial"] == 0
    call = adapter.applied[0]
    assert call["new_text"] == "rewritten text" and not call.get("delete")
    assert result["rewritten"] == 1


def test_evidence_gap_cited_empty_is_complete():
    assert evidence_gap([], [], True) is None
    assert evidence_gap([], ["a source"], False) is None


def test_evidence_gap_unavailable_beats_partial():
    assert evidence_gap(["e1", "e2"], ["only one source"], True) == "sources_unavailable"


def test_evidence_gap_exactly_at_limit_is_complete():
    assert evidence_gap(["e1"], ["x" * REDERIVE_SOURCE_CHARS], False) is None
    assert evidence_gap(
        [f"e{i}" for i in range(20)],
        ["x" * REDERIVE_SOURCE_CHARS for _ in range(20)],
        False,
    ) is None


def test_evidence_gap_over_limit_is_partial():
    assert evidence_gap(["e1"], ["x" * (REDERIVE_SOURCE_CHARS + 1)], False) == "partial_sources"
    assert evidence_gap(
        [f"e{i}" for i in range(21)],
        ["x" * REDERIVE_SOURCE_CHARS for _ in range(21)],
        False,
    ) == "partial_sources"


def test_evidence_gap_truncated_is_partial():
    assert evidence_gap(["e1"], ["a source"], True) == "partial_sources"


def _llm_adapter(backend) -> LLMAdapter:
    return LLMAdapter(
        base_url="http://example.invalid",
        api_key="k",
        chat_model="m",
        embed_model="e",
        backend=backend,
    )


class _ChatBackend:
    def __init__(self, answer="SUPPORTED: kept"):
        self.answer = answer
        self.calls = 0
        self.last_kw: dict = {}

    async def create_chat_completion(self, **kw):
        self.calls += 1
        self.last_kw = kw
        return self.answer


def test_llm_stops_adding_sources_at_total_char_limit():
    backend = _ChatBackend("SUPPORTED: kept")
    llm = _llm_adapter(backend)
    sources = [
        f"source-{i:02d}:" + "z" * (REDERIVE_SOURCE_CHARS - len(f"source-{i:02d}:"))
        for i in range(21)
    ]
    result = asyncio.run(
        llm.rederive_from_sources(kind="fact", name="Thing", current_text="old", sources=sources)
    )

    assert result == ("supported", "kept")
    assert backend.calls == 1
    prompt = backend.last_kw["user_prompt"]
    assert prompt.count("<source>") == 20
    assert "source-19" in prompt
    assert "source-20" not in prompt
