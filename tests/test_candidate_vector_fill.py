"""Offline tests for filling approval-founded scalar assertion vectors (#1973)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.services.candidate_service import CandidateService
from tests._candidate_mention_fakes import (
    CANDIDATE,
    EPISODE,
    SUBJECT,
    FakeIngest,
    MentionAdapter,
    approval_state,
    entity_row,
    processing,
)

pytestmark = pytest.mark.unit

QUOTE = "Apollo Service seats 6"
SECRET_QUOTE = "token ghp_" + "1234567890abcdef1234567890abcdef1234"


def _entity_payload() -> dict[str, Any]:
    return {
        "entity_uuid": SUBJECT,
        "rows": [
            {
                "attribute": "seats",
                "value_kind": "count",
                "unit": "",
                "operation": "absolute",
                "scope": "",
                "value": 6,
                "at": None,
                "quote": QUOTE,
            }
        ],
    }


@dataclass
class _FillAdapter(MentionAdapter):
    fill_rows: list[dict[str, Any]] = field(default_factory=list)
    read_calls: list[dict[str, Any]] = field(default_factory=list)
    stored_calls: list[dict[str, Any]] = field(default_factory=list)
    stored_result: int | None = None
    covered: set[str] = field(default_factory=set)
    epochs: dict[str, int] = field(default_factory=dict)
    recheck_since: list[dict[str, int]] = field(default_factory=list)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        self._rec("namespace_erasure_epochs")
        return list(self.epochs.items())

    def readable_ids(self, ids: list[str], *, since: dict[str, int]) -> set[str]:
        self.recheck_since.append(since)
        return set(ids) - self.covered

    def claim_candidate_approval(self, **kwargs: Any) -> dict[str, Any] | None:
        self._rec("claim_candidate_approval", **kwargs)
        current = (self.approval or {}).get("approval_state") or "pending"
        if current not in kwargs.get("allowed_from", ("pending", "failed")):
            return None
        claimed: dict[str, Any] = {
            "approval_state": "binding",
            "approval_token": "tok-1",
            "approval_tier": "user",
            "approval_started_at": "2026-01-01T00:00:00+00:00",
            "approval_subject_uuid": SUBJECT,
            "approval_erasure_epoch": 3,
            "namespace": "ns-b",
        }
        if self.approval is not None:
            self.approval = {**self.approval, **claimed}
        return claimed

    def unembedded_candidate_assertions(
        self, *, uuid: str | None, limit: int
    ) -> list[dict[str, Any]]:
        self._rec("unembedded_candidate_assertions", uuid=uuid, limit=limit)
        self.read_calls.append({"uuid": uuid, "limit": limit})
        return list(self.fill_rows)

    def store_candidate_assertion_vectors(
        self, *, rows: list[dict[str, Any]], embed_version: str
    ) -> int:
        self._rec(
            "store_candidate_assertion_vectors", rows=rows, embed_version=embed_version
        )
        self.stored_calls.append({"rows": rows, "embed_version": embed_version})
        return len(rows) if self.stored_result is None else self.stored_result


@dataclass
class _Lifecycle:
    graphiti_client: Any = None

    async def _check_contradictions_batch(self, candidates: list[dict[str, Any]], **_kw: Any) -> int:
        return 0


class _Embedder:
    def __init__(self, results: list[Any]) -> None:
        self.results = results
        self.calls: list[str] = []

    async def embed_query(self, text: str) -> Any:
        self.calls.append(text)
        result = self.results[min(len(self.calls) - 1, len(self.results) - 1)]
        if isinstance(result, BaseException):
            raise result
        return result


class _HangingEmbedder:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.calls: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        await asyncio.sleep(self.delay)
        return [0.5, 0.25]


def _service(
    adapter: _FillAdapter,
    *,
    embedder: Any = None,
    version: str | None = "v1",
    ingest_service: Any = None,
) -> CandidateService:
    return CandidateService(
        graph_adapter=adapter,
        lifecycle_service=_Lifecycle(graphiti_client=embedder),
        ingest_service=ingest_service,
        assertion_embed_version=version,
    )


def _pending_entity(**overrides: Any) -> _FillAdapter:
    return _FillAdapter(approval=approval_state(structured=_entity_payload(), **overrides))


def _rows() -> list[dict[str, Any]]:
    return [
        {"assertion_id": "a-1", "stated_span": QUOTE},
        {"assertion_id": "a-2", "stated_span": "second quote"},
    ]


def test_no_version_still_approves_without_reading_or_embedding() -> None:
    adapter = _pending_entity()
    embedder = _Embedder([[0.1, 0.2]])
    service = _service(adapter, embedder=embedder, version=None)

    result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "approved"
    assert embedder.calls == []
    assert adapter.read_calls == []
    assert adapter.stored_calls == []


def test_no_embed_query_client_returns_before_any_graph_read() -> None:
    adapter = _pending_entity()
    service = _service(adapter, embedder=SimpleNamespace(), version="v1")

    result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "approved"
    assert adapter.read_calls == []
    assert adapter.stored_calls == []


def test_a_raising_embedder_still_approves() -> None:
    adapter = _pending_entity()
    adapter.fill_rows = _rows()
    embedder = _Embedder([RuntimeError("provider exploded")])
    service = _service(adapter, embedder=embedder, version="v1")

    result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "approved"
    assert adapter.read_calls == [{"uuid": CANDIDATE, "limit": 20}]
    assert adapter.stored_calls == []


def test_a_hanging_embedder_still_approves_within_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _pending_entity()
    adapter.fill_rows = _rows()
    embedder = _HangingEmbedder(5.0)
    service = _service(adapter, embedder=embedder, version="v1")
    original = service.fill_missing_vectors

    async def small_budget(**kwargs: Any) -> int:
        return await original(budget_s=0.05, **kwargs)

    monkeypatch.setattr(service, "fill_missing_vectors", small_budget)

    started = time.monotonic()
    result = asyncio.run(service.approve(CANDIDATE))
    elapsed = time.monotonic() - started

    assert result["status"] == "approved"
    assert elapsed < 1.0
    assert len(embedder.calls) == 1


def test_stop_at_first_failure_but_store_the_earlier_vectors() -> None:
    adapter = _pending_entity()
    adapter.fill_rows = _rows()
    embedder = _Embedder([[0.1, 0.2], None])
    service = _service(adapter, embedder=embedder, version="v1")

    stored = asyncio.run(service.fill_missing_vectors(uuid=CANDIDATE))

    assert stored == 1
    assert embedder.calls == [QUOTE, "second quote"]
    assert adapter.stored_calls == [{
        "rows": [{"assertion_id": "a-1", "stated_span": QUOTE, "vector": [0.1, 0.2]}],
        "embed_version": "v1",
    }]


def test_an_erase_that_starts_mid_fill_stops_only_the_covered_quotes() -> None:
    adapter = _pending_entity()
    adapter.epochs = {"ns-b": 3}
    adapter.fill_rows = [*_rows(), {"assertion_id": "a-3", "stated_span": "third quote"}]

    class _ErasingEmbedder(_Embedder):
        async def embed_query(self, text: str) -> Any:
            adapter.covered.add("a-2")
            return await super().embed_query(text)

    embedder = _ErasingEmbedder([[0.1, 0.2]])
    service = _service(adapter, embedder=embedder, version="v1")

    stored = asyncio.run(service.fill_missing_vectors())

    assert stored == 2
    assert embedder.calls == [QUOTE, "third quote"]
    assert [row["assertion_id"] for row in adapter.stored_calls[0]["rows"]] == ["a-1", "a-3"]
    assert adapter.recheck_since == [{"ns-b": 3}] * 3
    assert adapter.calls.index("namespace_erasure_epochs") < adapter.calls.index(
        "unembedded_candidate_assertions"
    )


def test_resume_only_approve_does_not_embed_a_done_candidate() -> None:
    adapter = _FillAdapter(approval=approval_state(
        structured=_entity_payload(), approval_state="done"
    ))
    embedder = _Embedder([[0.1, 0.2]])
    service = _service(adapter, embedder=embedder, version="v1")

    result = asyncio.run(service.approve(CANDIDATE, resume_only=True))

    assert result["status"] == "already_approved"
    assert embedder.calls == []
    assert adapter.read_calls == []


def test_reapprove_of_a_done_candidate_embeds_its_rows() -> None:
    adapter = _FillAdapter(
        approval=approval_state(structured=_entity_payload(), approval_state="done"),
        fill_rows=_rows(),
    )
    embedder = _Embedder([[0.1, 0.2], [0.3, 0.4]])
    service = _service(adapter, embedder=embedder, version="v1")

    result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "already_approved"
    assert adapter.read_calls == [{"uuid": CANDIDATE, "limit": 20}]
    assert [row["assertion_id"] for row in adapter.stored_calls[0]["rows"]] == ["a-1", "a-2"]
    assert adapter.stored_calls[0]["embed_version"] == "v1"


def test_the_mention_form_also_embeds_its_founded_assertions() -> None:
    adapter = _FillAdapter(
        approval=approval_state(),
        episodes={EPISODE: processing("READY")},
        mention_rows=[entity_row()],
        fill_rows=_rows(),
    )
    embedder = _Embedder([[0.1, 0.2], [0.3, 0.4]])
    service = _service(
        adapter, embedder=embedder, version="v1", ingest_service=FakeIngest()
    )

    result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "approved"
    assert adapter.read_calls == [{"uuid": CANDIDATE, "limit": 20}]
    assert [row["assertion_id"] for row in adapter.stored_calls[0]["rows"]] == ["a-1", "a-2"]


def test_the_log_holds_no_quote_or_exception_text(caplog: pytest.LogCaptureFixture) -> None:
    adapter = _pending_entity()
    adapter.fill_rows = [
        {"assertion_id": "a-1", "stated_span": SECRET_QUOTE},
    ]
    embedder = _Embedder([RuntimeError("SECRET_EXCEPTION_TEXT " + QUOTE)])
    service = _service(adapter, embedder=embedder, version="v1")

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(service.approve(CANDIDATE))

    assert result["status"] == "approved"
    assert SECRET_QUOTE not in caplog.text
    assert "SECRET_EXCEPTION_TEXT" not in caplog.text
    assert QUOTE not in caplog.text
    assert "RuntimeError" in caplog.text


def test_scrubbed_text_goes_to_the_embedder() -> None:
    adapter = _pending_entity()
    adapter.fill_rows = [{"assertion_id": "a-1", "stated_span": SECRET_QUOTE}]
    embedder = _Embedder([[0.1, 0.2]])
    service = _service(adapter, embedder=embedder, version="v1")

    stored = asyncio.run(service.fill_missing_vectors(uuid=CANDIDATE))

    assert stored == 1
    assert len(embedder.calls) == 1
    assert "1234567890abcdef1234567890abcdef1234" not in embedder.calls[0]
    assert embedder.calls[0] != SECRET_QUOTE
    assert adapter.stored_calls[0]["rows"][0]["stated_span"] == SECRET_QUOTE


def test_startup_gives_the_service_the_configured_embed_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the version the fill silently does nothing, so the wiring has its own test."""
    from menhir.config import MemorySettings
    from menhir.core import bootstrap

    class _Inert:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    class _Factory:
        @classmethod
        def from_settings(cls, _settings: Any) -> Any:
            return SimpleNamespace()

        @classmethod
        def from_settings_with_capabilities(cls, _settings: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace()

    for name in ("open_graph_store", "MemoryGraphAdapter", "RecallService"):
        monkeypatch.setattr(bootstrap, name, _Inert)
    monkeypatch.setattr(bootstrap, "GraphitiClient", _Factory)
    monkeypatch.setattr(bootstrap, "LLMAdapter", _Factory)
    monkeypatch.setattr(bootstrap, "view_embedder_version", lambda _settings: "startup-version")

    built = bootstrap.build_memory_services(settings=MemorySettings())

    assert built.candidate_service.assertion_embed_version == "startup-version"


def test_uuid_none_fills_across_every_candidate() -> None:
    adapter = _FillAdapter(approval=approval_state(structured=_entity_payload()))
    adapter.fill_rows = _rows()
    embedder = _Embedder([[0.1, 0.2], [0.3, 0.4]])
    service = _service(adapter, embedder=embedder, version="v1")

    stored = asyncio.run(service.fill_missing_vectors())

    assert stored == 2
    assert adapter.read_calls == [{"uuid": None, "limit": 20}]
