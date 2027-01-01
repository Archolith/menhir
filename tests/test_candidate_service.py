"""Unit tests for CandidateService (approve/reject of CANDIDATE-tier nodes)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from menhir.services.candidate_service import CandidateService
from tests._erasure_fence_fakes import admit_copies


@dataclass
class _FakeAdapter:
    """Records candidate-transition calls; behaviour driven by attributes."""

    candidate: dict[str, Any] | None = None
    promote_result: bool = True
    reject_result: bool = True
    calls: list[str] = field(default_factory=list)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        return []

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        self.calls.append(f"fetch:{uuid}" if namespace is None else f"fetch:{uuid}:{namespace}")
        return self.candidate

    def read_candidate_approval(self, *, uuid: str, namespace: str | None) -> None:
        return None

    def promote_candidate(
        self, uuid: str, *, namespace: str | None = None, name_embedding: list[float] | None = None
    ) -> bool:
        self.calls.append(f"promote:{uuid}" if namespace is None else f"promote:{uuid}:{namespace}")
        return self.promote_result

    def reject_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        self.calls.append(f"reject:{uuid}" if namespace is None else f"reject:{uuid}:{namespace}")
        return self.reject_result

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(
            f"list:{source}:{limit}" if namespace is None else f"list:{source}:{limit}:{namespace}"
        )
        return [{"uuid": "c1"}]


@dataclass
class _FakeLifecycle:
    """Stub LifecycleService exposing only the contradiction-check seam."""

    conflicts: int = 0
    raise_error: bool = False
    batches: list[list[dict[str, Any]]] = field(default_factory=list)

    async def _check_contradictions_batch(self, candidates: list[dict[str, Any]], **_kw: Any) -> int:
        self.batches.append(candidates)
        if self.raise_error:
            raise RuntimeError("search down")
        return self.conflicts


def _service(adapter: _FakeAdapter, lifecycle: _FakeLifecycle) -> CandidateService:
    return CandidateService(graph_adapter=adapter, lifecycle_service=lifecycle)  # type: ignore[arg-type]


@pytest.mark.unit
def test_approve_promotes_then_runs_contradiction_check() -> None:
    adapter = _FakeAdapter(candidate={"uuid": "c1", "content": "x", "name": "n", "cluster_id": "P1"})
    lifecycle = _FakeLifecycle(conflicts=2)
    result = asyncio.run(_service(adapter, lifecycle).approve("c1"))

    assert result["status"] == "approved"
    assert result["scope"] == "PERSISTENT"
    assert result["conflicts_detected"] == 2
    assert result["cluster_id"] == "P1"
    # Order matters: promote happens before the contradiction check.
    assert adapter.calls == ["fetch:c1", "promote:c1"]
    assert lifecycle.batches == [[{"uuid": "c1", "content": "x", "name": "n"}]]


@pytest.mark.unit
def test_approve_missing_candidate_is_not_found_and_does_not_promote() -> None:
    adapter = _FakeAdapter(candidate=None)
    lifecycle = _FakeLifecycle()
    result = asyncio.run(_service(adapter, lifecycle).approve("missing"))

    assert result["status"] == "not_found"
    assert "promote:missing" not in adapter.calls
    assert lifecycle.batches == []


@pytest.mark.unit
def test_approve_check_failure_does_not_block_promotion() -> None:
    adapter = _FakeAdapter(candidate={"uuid": "c1", "content": "x", "name": "n"})
    lifecycle = _FakeLifecycle(raise_error=True)
    result = asyncio.run(_service(adapter, lifecycle).approve("c1"))

    assert result["status"] == "approved"
    assert result["conflicts_detected"] == 0
    assert "promote:c1" in adapter.calls


@pytest.mark.unit
def test_reject_deletes_candidate() -> None:
    adapter = _FakeAdapter(candidate={"uuid": "c1", "cluster_id": "P1"})
    result = asyncio.run(_service(adapter, _FakeLifecycle()).reject("c1"))

    assert result["status"] == "rejected"
    assert result["cluster_id"] == "P1"
    assert adapter.calls == ["fetch:c1", "reject:c1"]


@pytest.mark.unit
def test_reject_missing_candidate_is_not_found() -> None:
    adapter = _FakeAdapter(candidate=None)
    result = asyncio.run(_service(adapter, _FakeLifecycle()).reject("missing"))
    assert result["status"] == "not_found"
    assert "reject:missing" not in adapter.calls


@pytest.mark.unit
def test_list_candidates_delegates_to_adapter() -> None:
    adapter = _FakeAdapter()
    out = asyncio.run(_service(adapter, _FakeLifecycle()).list_candidates(source="painscan-friction", limit=5))
    assert out == [{"uuid": "c1"}]
    assert adapter.calls == ["list:painscan-friction:5"]


@pytest.mark.unit
def test_whitespace_namespace_is_stripped_and_not_forwarded() -> None:
    """S4.1.1 F11: whitespace-only namespace is omitted; padded namespace is stripped."""
    adapter = _FakeAdapter(candidate={"uuid": "c1", "content": "x", "name": "n"})
    svc = _service(adapter, _FakeLifecycle())
    asyncio.run(svc.list_candidates(namespace="   "))
    asyncio.run(svc.list_candidates(namespace=" work "))
    asyncio.run(svc.approve("c1", namespace="   "))
    asyncio.run(svc.reject("c1", namespace=" work "))
    assert adapter.calls == [
        "list:None:100",
        "list:None:100:work",
        "fetch:c1",
        "promote:c1",
        "fetch:c1:work",
        "reject:c1:work",
    ]


@pytest.mark.unit
def test_name_embedding_scrub_failure_is_best_effort_and_logs_uuid(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """S4.1.1 F03/F10: scrub error inside _name_embedding never blocks approval and logs uuid."""
    import logging

    import menhir.services.candidate_service as cs_mod

    monkeypatch.setattr(cs_mod, "ensure_scrubbed", lambda _v: (_ for _ in ()).throw(RuntimeError("boom")))
    adapter = _FakeAdapter(candidate={"uuid": "cand-42", "content": "x", "name": "n"})
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(_service(adapter, _FakeLifecycle()).approve("cand-42"))
    assert result["status"] == "approved"
    assert result["name_embedded"] is False
    assert "cand-42" in caplog.text


@pytest.mark.unit
def test_group5_candidate_and_todo_writers_scrub_source_type_and_strength() -> None:
    """S4.1.1 F02 & S4.3.5 F09: scrub source/type/evidence_strength on Neo4j+Falkor candidates and todos."""
    from menhir.infrastructure.candidate_repository import normalize_candidate_inputs
    from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorCandidateRepository
    from menhir.infrastructure.falkor_backend.todos_and_artifacts_todo_create import (
        FalkorTodoCreateMixin,
    )
    from menhir.infrastructure.todo_repository_create import TodoCreateMixin

    secret = "ghp_" + "1234567890abcdef1234567890abcdef1234"
    norm = normalize_candidate_inputs(
        content="ok",
        source=f"src-{secret}",
        cluster_id="c1",
        label="lbl",
        type=f"type-{secret}",
        evidence_strength=f"strong-{secret}",
        now="2026-12-22T00:00:00Z",
    )
    assert secret not in norm.source
    assert secret not in norm.type
    assert secret not in norm.evidence_strength

    falkor_cand_params: list[dict[str, Any]] = []

    class _FalkorCandRepo:
        cypher_engine = "falkor"

        def execute(self, _q, params=None):
            # The erase admission reads through this repo too; only the candidate write counts.
            if "MERGE (n:Entity" in _q:
                falkor_cand_params.append(params or {})
            return []

    FalkorCandidateRepository(admit_copies(_FalkorCandRepo())).create_candidate(
        content="ok", source=f"src-{secret}", cluster_id="c1", label="lbl"
    )
    assert secret not in str(falkor_cand_params[0]["source"])

    neo4j_params: list[dict[str, Any]] = []

    class _Neo4j:
        def execute(self, _q, params=None):
            neo4j_params.append(params or {})
            return []

    class _Neo4jTodo(TodoCreateMixin):
        def __init__(self) -> None:
            self.neo4j = admit_copies(_Neo4j())

        def _known_projects(self, _ns):
            return frozenset()

        def _write_locations(self, *_a, **_k):
            return [], []

    _Neo4jTodo().create_todo(content="check", source=f"src-{secret}")
    assert secret not in str(neo4j_params[0]["source"])

    falkor_params: list[dict[str, Any]] = []

    class _FalkorRepo:
        def execute(self, _q, params=None):
            falkor_params.append(params or {})
            return []

    class _FalkorTodo(FalkorTodoCreateMixin):
        def __init__(self) -> None:
            self._repo = admit_copies(_FalkorRepo())

        def _write_locations(self, *_a, **_k):
            return [], []

    _FalkorTodo().create_todo("check", source=f"src-{secret}")
    assert secret not in str(falkor_params[0]["source"])


@pytest.mark.unit
def test_approve_carries_namespace_into_contradiction_check() -> None:
    adapter = _FakeAdapter(
        candidate={"uuid": "c1", "content": "x", "name": "n", "namespace": "tenant-a"}
    )
    lifecycle = _FakeLifecycle()
    result = asyncio.run(_service(adapter, lifecycle).approve("c1"))

    assert result["status"] == "approved"
    assert lifecycle.batches == [
        [{"uuid": "c1", "content": "x", "name": "n", "namespace": "tenant-a"}]
    ]


@pytest.mark.unit
def test_approve_mention_candidate_without_ingest_service_is_unsupported_and_does_not_promote() -> None:
    adapter = _FakeAdapter(
        candidate={
            "uuid": "c1",
            "content": "x",
            "name": "n",
            "structured": {"mention": "my brother", "kind": "Person", "rows": []},
        }
    )
    lifecycle = _FakeLifecycle()
    adapter.read_candidate_approval = lambda *, uuid, namespace: {
        "uuid": uuid,
        "approval_state": "pending",
        "structured": {"mention": "my brother", "kind": "Person", "rows": []},
    }
    result = asyncio.run(_service(adapter, lifecycle).approve("c1"))

    assert result["status"] == "unsupported"
    assert result["uuid"] == "c1"
    assert result["reason"] == "ingest_unavailable"
    assert "promote:c1" not in adapter.calls
    assert lifecycle.batches == []


@pytest.mark.unit
def test_approve_plain_candidate_none_structured_is_unchanged() -> None:
    adapter = _FakeAdapter(
        candidate={"uuid": "c1", "content": "x", "name": "n", "structured": None}
    )
    lifecycle = _FakeLifecycle()
    result = asyncio.run(_service(adapter, lifecycle).approve("c1"))
    assert result["status"] == "approved"
    assert "promote:c1" in adapter.calls
