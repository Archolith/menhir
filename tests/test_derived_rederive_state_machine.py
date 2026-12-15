"""State-machine regressions for derived rederive (#202/#203/#205 + source_times)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.llm import LLMAdapter
from menhir.services import derived_rederive as dr
from menhir.services.derived_rederive import MAX_ATTEMPTS, MAX_EMBED_ATTEMPTS, run_derived_rederive
from tests.test_derived_rederive_unit import FakeAdapter, FakeLLM, _item, _repair


def _run(adapter, llm, **kw):
    return asyncio.run(run_derived_rederive(adapter, llm, **kw))


class _Backend:
    def __init__(self, answer="UNSUPPORTED"):
        self.answer = answer
        self.calls = 0
        self.last_kw: dict[str, Any] = {}

    async def create_chat_completion(self, **kw):
        self.calls += 1
        self.last_kw = kw
        return self.answer


def _llm_adapter(backend) -> LLMAdapter:
    return LLMAdapter(
        base_url="http://example.invalid", api_key="k", chat_model="m", embed_model="e",
        backend=backend,
    )


def test_llm_entity_unsupported_returns_unsupported_tuple():
    llm = _llm_adapter(_Backend("UNSUPPORTED"))
    result = asyncio.run(
        llm.rederive_from_sources(kind="entity", name="Thing", current_text="old", sources=["s"])
    )
    assert result == ("unsupported", None)


def test_llm_source_times_rendered_in_prompt():
    backend = _Backend("SUPPORTED: new summary")
    llm = _llm_adapter(backend)
    result = asyncio.run(
        llm.rederive_from_sources(
            kind="entity", name="Thing", current_text="old", sources=["alpha", "beta"],
            source_times=["2026-01-02T03:04:05Z", None],
        )
    )
    assert result == ("supported", "new summary")
    assert "2026-01-02T03:04:05Z" in repr(backend.last_kw)
    assert "alpha" in repr(backend.last_kw)


def test_source_times_passed_through_service_when_present():
    captured: dict[str, Any] = {}

    class _CapturingLLM:
        async def rederive_from_sources(self, **kw):
            captured.update(kw)
            return ("supported", "new fact")

    item = _item(sources=("s1", "s2"))
    item["source_times"] = ["2026-01-02T00:00:00Z", None]
    adapter = FakeAdapter({("fact", "u1"): item}, [_repair()])
    result = _run(adapter, _CapturingLLM())
    assert result["rewritten"] == 1
    assert captured["source_times"] == ["2026-01-02T00:00:00Z", None]


def test_entity_unsupported_clears_summary_done_not_failed():
    adapter = FakeAdapter({("entity", "u1"): _item()}, [_repair("entity")])
    result = _run(adapter, FakeLLM(("unsupported", None)))
    assert result["rewritten"] == 1 and result["deleted"] == 0 and result["failed"] == 0
    assert result["errors"] == 0
    call = adapter.applied[0]
    assert call["new_text"] == "" and not call.get("delete")
    assert adapter.repairs["k1"]["status"] == "done"
    assert adapter.repairs["k1"]["attempts"] == 0


def test_entity_unsupported_through_real_llm_clears_summary():
    adapter = FakeAdapter({("entity", "u1"): _item()}, [_repair("entity")])
    result = _run(adapter, _llm_adapter(_Backend("UNSUPPORTED")))
    assert result["rewritten"] == 1 and result["failed"] == 0
    assert adapter.applied[0]["new_text"] == "" and not adapter.applied[0].get("delete")
    assert adapter.repairs["k1"]["status"] == "done"


def test_outer_exception_records_failure_and_failed_count_after_max_attempts(monkeypatch):
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(dr, "record_failure_event", lambda **kw: events.append(kw) or True)

    class _LoadRaises(FakeAdapter):
        def load_derived_rederive_item(self, kind, uuid, namespace=None):
            raise RuntimeError("graph down for this item")

    adapter = _LoadRaises({("fact", "u1"): _item()}, [_repair()])
    llm = FakeLLM(("supported", "x"))
    for _ in range(MAX_ATTEMPTS - 1):
        result = _run(adapter, llm)
        assert result["errors"] == 1 and result["failed"] == 0
        assert adapter.repairs["k1"]["status"] == "pending"
    result = _run(adapter, llm)
    assert result["errors"] == 1 and result["failed"] == 1
    assert adapter.repairs["k1"]["status"] == "failed"
    assert adapter.repairs["k1"]["attempts"] == MAX_ATTEMPTS
    assert len(events) == 1
    assert events[0]["failure_stage"] == "rederive_attempts_exhausted"
    assert events[0]["error_type"] == "RuntimeError"


def test_outer_exception_recorder_raising_does_not_crash():
    class _LoadRaises(FakeAdapter):
        def load_derived_rederive_item(self, kind, uuid, namespace=None):
            raise RuntimeError("graph down")

        def record_derived_rederive_failure(self, repair_key, error_class, max_attempts):
            raise RuntimeError("recorder down")

    adapter = _LoadRaises({("fact", "u1"): _item()}, [_repair()])
    result = _run(adapter, FakeLLM(("supported", "x")))
    assert result["errors"] == 1 and result["failed"] == 0


def test_malformed_row_marked_terminal():
    repairs = [
        {"repair_key": "bad1", "item_kind": "bogus", "item_uuid": "u1", "namespace": "default"},
        {"repair_key": "bad2", "item_kind": "fact", "item_uuid": "", "namespace": "default"},
    ]
    adapter = FakeAdapter({}, repairs)
    llm = FakeLLM(("supported", "x"))
    result = _run(adapter, llm)
    assert result["processed"] == 0 and llm.calls == 0
    assert adapter.repairs["bad1"]["status"] == "obsolete"
    assert adapter.repairs["bad2"]["status"] == "obsolete"


class _ReembedAdapter(FakeAdapter):
    def list_embed_pending_derived_rederive(self, limit):
        return [r for r in self.repairs.values() if r["status"] == "embed_pending"][:limit]

    def defer_derived_rederive(self, repair_key):
        return True

    def record_derived_rederive_embed_failure(self, repair_key, error_class, max_attempts):
        r = self.repairs[repair_key]
        r["embed_attempts"] = r.get("embed_attempts", 0) + 1
        r["last_error"] = error_class
        if r["embed_attempts"] >= max_attempts:
            r["status"] = "embed_failed"
        return r["status"]

    def apply_derived_rederive(self, **kw):
        if kw.get("reembed"):
            raise GraphOperationNotImplemented("falkor", "apply_derived_rederive")
        return super().apply_derived_rederive(**kw)


class _Embedder:
    def __init__(self):
        self.calls: list[str] = []

    async def embed_query(self, text):
        self.calls.append(text)
        return [0.5, 0.25]


def test_reembed_graph_operation_not_implemented_spends_no_attempt():
    item = _item()
    item["pending"] = False
    item["text"] = "new fact"
    adapter = _ReembedAdapter({("fact", "u1"): item}, [_repair()])
    adapter.repairs["k1"]["status"] = "embed_pending"
    adapter.repairs["k1"]["embed_attempts"] = 0
    result = _run(adapter, FakeLLM(("supported", "new fact")), embedder=_Embedder())
    assert result["stopped"] == "missing_operation"
    assert result["errors"] == 0
    assert adapter.repairs["k1"]["status"] == "embed_pending"
    assert adapter.repairs["k1"].get("embed_attempts", 0) == 0
    assert MAX_EMBED_ATTEMPTS > 0


@pytest.fixture(params=["neo4j", "falkor"])
def matrix_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"falkordblite not installed on this host: {exc}")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "state-machine.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _restore_source(store, edge, ep1, ep2, ns):
    """Put the edge back over [ep1, ep2] and recreate ep1 so the same repair key is flagged again."""
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() SET r.episodes = [$ep1, $ep2]",
        {"edge": edge, "ep1": ep1, "ep2": ep2},
    )
    store.execute(
        "CREATE (:Episodic {uuid: $ep1, namespace: $ns, group_id: $ns, content: 'one'})",
        {"ep1": ep1, "ns": ns},
    )


@pytest.mark.online
def test_reflag_after_terminal_repair_resets_to_pending_dual_backend(matrix_store):
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    store = matrix_store
    ns = f"ns-reflag-{uuid4().hex[:8]}"
    ep1, ep2 = f"ep1-{uuid4().hex}", f"ep2-{uuid4().hex}"
    e1, e2, edge = f"e1-{uuid4().hex}", f"e2-{uuid4().hex}", f"edge-{uuid4().hex}"
    store.execute(
        """
        CREATE (:Episodic {uuid: $ep1, namespace: $ns, group_id: $ns, content: 'one'})
        CREATE (:Episodic {uuid: $ep2, namespace: $ns, group_id: $ns, content: 'two'})
        CREATE (a:Entity {uuid: $e1, name: 'A', namespace: $ns, group_id: $ns})
        CREATE (b:Entity {uuid: $e2, name: 'B', namespace: $ns, group_id: $ns})
        CREATE (a)-[:RELATES_TO {uuid: $edge, name: 'REL', fact: 'secret fact',
                                  episodes: [$ep1, $ep2], namespace: $ns, group_id: $ns}]->(b)
        """,
        {"e1": e1, "e2": e2, "edge": edge, "ep1": ep1, "ep2": ep2, "ns": ns},
    )
    queries = MemoryQueryRepository(store)

    def _repair_row():
        rows = store.execute(
            "MATCH (rr:DerivedRederiveRepair {item_uuid: $k}) "
            "RETURN rr.status AS status, rr.attempts AS attempts, "
            "rr.embed_attempts AS embed_attempts, rr.last_error AS last_error, "
            "rr.last_attempt_at AS last_attempt_at, rr.namespace AS namespace",
            {"k": edge},
        )
        return dict(rows[0]) if rows else None

    res = queries.delete_memory_with_scalar_cascade(ep1, operation_id=f"op1-{uuid4().hex}", erased_uuids=[ep1])
    row = _repair_row()
    assert row is not None and row["status"] == "pending", res

    # Complete the repair to a terminal state with stale counters/error/namespace.
    store.execute(
        "MATCH (rr:DerivedRederiveRepair {item_uuid: $k}) "
        "SET rr.status = 'done', rr.attempts = 3, rr.embed_attempts = 2, "
        "rr.last_error = 'boom', rr.last_attempt_at = '2026-01-01T00:00:00Z'",
        {"k": edge},
    )
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() "
        "SET r.fact = 'rewritten fact', r.rederive_pending = null, r.rederive_flagged_at = null",
        {"edge": edge},
    )

    # Re-flag the same edge (same repair key) by erasing its remaining source.
    _restore_source(store, edge, ep1, ep2, ns)
    queries.delete_memory_with_scalar_cascade(ep1, operation_id=f"op2-{uuid4().hex}", erased_uuids=[ep1])
    row = _repair_row()
    assert row["status"] == "pending"
    assert row["attempts"] == 0 and row["embed_attempts"] == 0
    assert row["last_error"] is None and row["last_attempt_at"] is None
    assert row["namespace"] == ns

    # A pending row is never touched by a further re-flag.
    store.execute(
        "MATCH (rr:DerivedRederiveRepair {item_uuid: $k}) SET rr.attempts = 2",
        {"k": edge},
    )
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $edge}]->() SET r.fact = 'again', r.episodes = [$ep2]",
        {"edge": edge, "ep2": ep2},
    )
    _restore_source(store, edge, ep1, ep2, ns)
    queries.delete_memory_with_scalar_cascade(ep1, operation_id=f"op3-{uuid4().hex}", erased_uuids=[ep1])
    row = _repair_row()
    assert row["status"] == "pending" and row["attempts"] == 2
