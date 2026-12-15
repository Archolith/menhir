"""S1 W16: every recall-family read result is credential-scrubbed, fail closed."""
from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.backend_protocol import MemoryBackend
from menhir.domain.payload_scrub import PayloadScrubFailed
from menhir.domain.recall import RecallResult, ScoredMemory, ScalarAuthorityVerdict
from menhir.domain.recall_secret_guard import WITHHELD_NOTE, scrub_recall_result
from menhir.services import recall_pipeline_history, timeline_service

# Only symbols that exist on the base commit are imported at module level, so this file collects
# and runs there: each test below drives an entry point that already existed before the fix.
CANARY = "AKIAIOSFODNN7EXAMPLE"


def _memory(**kw) -> ScoredMemory:
    base = dict(
        uuid="u1", name="n", content="c", scope="SEMANTIC", memory_type="SEMANTIC",
        final_score=0.5, breakdown=None,
    )
    base.update(kw)
    return ScoredMemory(**base)  # type: ignore[arg-type]


def _verdict() -> ScalarAuthorityVerdict:
    return ScalarAuthorityVerdict(
        kind="current", status="leads", subject_uuid="s", attribute="a", scope="x",
        value_kind="text", unit="", value=f"key {CANARY}", valid_at=None, view_uuid=None,
        has_foundation=True,
    )


def _leaky_result() -> RecallResult:
    return RecallResult(
        query=f"q {CANARY}", preset="default", candidates_evaluated=1, nodes_touched=0,
        results=[_memory(
            review_reason=f"r {CANARY}", stale_anchor_info={"why": f"s {CANARY}"},
            provenance={"src": f"p {CANARY}"},
        )],
        note=f"n {CANARY}", search_error=f"e {CANARY}", authority_layer=(_verdict(),),
    )


def test_recall_result_scrubs_every_text_field() -> None:
    out = scrub_recall_result(_leaky_result())
    assert CANARY not in repr(out)
    assert out.preset == "default" and out.results[0].uuid == "u1"


def test_recall_scan_failure_withholds_all_text_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_text: str):
        raise RuntimeError("down")

    monkeypatch.setattr("menhir.domain.recall_secret_guard.redact", boom)
    out = scrub_recall_result(_leaky_result())
    assert CANARY not in repr(out)
    assert out.results == [] and out.authority_layer is None and out.search_error is None
    assert WITHHELD_NOTE in (out.note or "")


def test_run_recall_history_scrubs_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    service = MagicMock()
    service.graphiti_client.embed_query = AsyncMock(return_value=[0.1])
    service.graph_adapter.search_episode_embeddings = MagicMock(return_value=[
        {"uuid": "e1", "content": f"token {CANARY}", "cosine": 0.9, "source": f"src {CANARY}"},
    ])
    out = asyncio.run(recall_pipeline_history.run_recall_history(service, f"find {CANARY}"))
    assert CANARY not in repr(out)
    assert out.memories[0].uuid == "e1"

    def boom(_text: str):
        raise RuntimeError("down")

    monkeypatch.setattr("menhir.domain.recall_secret_guard.redact", boom)
    with pytest.raises(PayloadScrubFailed):
        asyncio.run(recall_pipeline_history.run_recall_history(service, "find"))


def test_run_recall_timeline_scrubs() -> None:
    adapter = MagicMock()
    adapter.timeline_page = MagicMock(return_value=[{
        "uuid": "e1", "valid_at": "2026-01-01T00:00:00+00:00", "created_at": None,
        "session_id": f"s {CANARY}", "source": "x", "content": f"leak {CANARY}",
    }])
    service = MagicMock(graph_adapter=adapter)
    out = asyncio.run(timeline_service.run_recall_timeline(
        service, window_from="2026-01-01T00:00:00+00:00", detail="full",
    ))
    assert out.entries and CANARY not in repr(out)


def test_scrub_read_result_off_policy_is_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.domain.recall_secret_guard import scrub_read_result

    monkeypatch.setenv("MENHIR_SECRET_POLICY", "off")
    res = _leaky_result()
    assert scrub_read_result(res) is res


def test_explorer_kwargs_only_template_context_is_scrubbed() -> None:
    from menhir.explorer.explorer_app_core import TEMPLATES

    captured: dict = {}

    def fake(self, *args, **kwargs):
        captured.update(kwargs=kwargs, args=args)
        return None

    from starlette.templating import Jinja2Templates

    original = Jinja2Templates.TemplateResponse
    Jinja2Templates.TemplateResponse = fake  # type: ignore[method-assign]
    try:
        TEMPLATES.TemplateResponse("_x.html", context={"v": CANARY})
    finally:
        Jinja2Templates.TemplateResponse = original  # type: ignore[method-assign]
    assert CANARY not in repr(captured)


def test_remote_backend_client_is_scrub_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.core.backend_scrub import ScrubbingBackend
    from menhir.core.runtime import _state
    from menhir.mcp import service_access
    from menhir.config.settings_model import MemorySettings

    monkeypatch.setattr(_state, "built", None)
    monkeypatch.setattr(_state, "session", None)
    monkeypatch.setattr(service_access, "get_mcp_session", lambda settings=None: MagicMock())
    settings = MemorySettings(backend_url="https://menhir.example", api_key="k")
    assert isinstance(service_access.build_memory_backend(settings), ScrubbingBackend)


def test_memory_backend_protocol_has_no_sync_data_methods() -> None:
    """ScrubbingBackend passes sync callables through, so none may return data."""
    sync = [
        n for n, f in inspect.getmembers(MemoryBackend, inspect.isfunction)
        if not n.startswith("_") and not inspect.iscoroutinefunction(f)
        and not inspect.isasyncgenfunction(f)
    ]
    assert sync == []


# --- Entry-point counterexamples: each drives a function that exists on the base commit. ---


def test_run_recall_entry_point_scrubs_every_field(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.services import recall_pipeline_run

    async def fake_run(_service, _query, **_kw):
        return _leaky_result()

    monkeypatch.setattr(recall_pipeline_run, "_run_recall", fake_run)
    out = asyncio.run(recall_pipeline_run.run_recall(MagicMock(), "q"))
    assert CANARY not in repr(out)
    assert out.results[0].uuid == "u1"


def test_run_recall_entry_point_withholds_everything_when_the_scan_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.services import recall_pipeline_run

    async def fake_run(_service, _query, **_kw):
        return _leaky_result()

    def boom(_text: str):
        raise RuntimeError("down")

    monkeypatch.setattr(recall_pipeline_run, "_run_recall", fake_run)
    monkeypatch.setattr("menhir.domain.recall_secret_guard.redact", boom)
    out = asyncio.run(recall_pipeline_run.run_recall(MagicMock(), "q"))
    assert CANARY not in repr(out)
    assert out.results == []


def _remote_backend(monkeypatch: pytest.MonkeyPatch):
    from menhir.config.settings_model import MemorySettings
    from menhir.core.runtime import _state
    from menhir.mcp import service_access

    monkeypatch.setattr(_state, "built", None)
    monkeypatch.setattr(_state, "session", None)
    monkeypatch.setattr(service_access, "get_mcp_session", lambda settings=None: MagicMock())
    return service_access.build_memory_backend(
        MemorySettings(backend_url="https://menhir.example", api_key="k")
    )


def test_remote_backend_results_are_scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.core.backend_client import BackendClient

    monkeypatch.setattr(
        BackendClient, "list_todos", AsyncMock(return_value=[{"uuid": "t1", "content": f"k {CANARY}"}])
    )
    backend = _remote_backend(monkeypatch)
    rows = asyncio.run(backend.list_todos(status="open"))
    assert CANARY not in repr(rows) and rows[0]["uuid"] == "t1"


def test_review_inbox_over_the_remote_backend_is_scrubbed_and_keeps_its_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.core.backend_client import BackendClient
    from menhir.mcp.tools.ops.review_inbox import ReviewInboxTool

    for name in (
        "list_conflict_groups", "list_episode_processing", "list_todos", "list_artifact_questions",
    ):
        monkeypatch.setattr(BackendClient, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(
        BackendClient, "list_candidates",
        AsyncMock(return_value=[{"uuid": "c1", "label": f"key {CANARY}", "namespace": "n"}]),
    )
    backend = _remote_backend(monkeypatch)
    tool = ReviewInboxTool()
    tool.get_backend = MagicMock(return_value=backend)  # type: ignore[method-assign]
    out = asyncio.run(tool.endpoint())
    assert CANARY not in out
    assert "every namespace this client can read" in out


def test_id_like_values_survive_the_read_scrub_byte_identical() -> None:
    """uuid4/uuid5, recall cursors and namespace keys are never redacted (and keep identity)."""
    import uuid

    from menhir.domain.recall_secret_guard import scrub_read_result
    from menhir.domain.self_identity import self_uuid_for_namespace
    from menhir.domain.timeline import TimelineResult, encode_cursor

    ids = [
        str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid5(uuid.NAMESPACE_URL, "menhir-self:ns")),
        self_uuid_for_namespace("tenant-a"),
    ]
    namespaces = [
        "default", "tenant-a", "user:alice", "ns-" + uuid.uuid4().hex, "0123456789abcdef" * 4,
    ]
    cursors = [
        encode_cursor(("2026-01-01T00:00:00+00:00", None, ids[0]), "after", ns, ids[1])
        for ns in namespaces
    ]
    cursors.append(encode_cursor(
        ("2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", ids[2]), "before", namespaces[1],
        None, window_from="2026-01-01", window_to="2026-02-01",
    ))
    timeline = TimelineResult(
        thread=namespaces[1], subject_uuid=ids[0], subject_name="n", entries=(),
        prev_cursor=cursors[0], next_cursor=cursors[-1], histories=(), note=None,
    )
    out = scrub_read_result(timeline)
    assert out is timeline
    assert (out.thread, out.subject_uuid, out.prev_cursor, out.next_cursor) == (
        namespaces[1], ids[0], cursors[0], cursors[-1],
    )
    for ident in ids:
        res = scrub_recall_result(RecallResult(
            query="q", preset="default", candidates_evaluated=1, nodes_touched=0,
            results=[_memory(uuid=ident, scope=namespaces[2], name=namespaces[3])],
        ))
        assert res.results[0].uuid == ident and res.results[0].scope == namespaces[2]
        assert res.results[0].name == namespaces[3]
    for text in [*ids, *namespaces, *cursors]:
        from menhir.domain.secret_scrub import redact

        assert redact(text)[0] == text
