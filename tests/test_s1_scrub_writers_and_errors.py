"""S1 W22/W25: remaining writers scrub before storage; errors and logs carry no raw content."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.backend_scrub import ScrubbingBackend
from menhir.domain.secret_scrub import SecretRefused
from menhir.infrastructure.base.artifact_create import artifact_create_params
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.structure_queries_core import _scrub_signature
from menhir.infrastructure.todo_repository import TodoRepository
from menhir.services.ingest_intake import IngestIntakeMixin

pytestmark = pytest.mark.unit

AWS = "AKIAIOSFODNN7EXAMPLE"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def _neo4j() -> MagicMock:
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    neo4j.execute_write.side_effect = lambda work: work(neo4j)
    return neo4j


def _seen(neo4j: MagicMock) -> str:
    return " ".join(
        repr(call.args[1:]) + repr(call.kwargs) for call in neo4j.execute.call_args_list
    )


def test_pending_episode_name_is_scrubbed() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _neo4j()
    repo.create_pending_episode(
        episode_uuid="e1", name=f"episode-{AWS}", content="c", session_id="s", user_id="u",
        source="claude-code", source_confidence=0.5,
    )
    assert AWS not in _seen(repo.neo4j)


def test_artifact_anchors_evidence_and_id_are_scrubbed() -> None:
    params = artifact_create_params(
        artifact_id=f"id-{AWS}", artifact_type="doc", summary="s", source="test",
        status="candidate", body="b",
        evidence=[{"kind": "doc", "ref": f"see {GITHUB}", "note": f"n {AWS}"}],
        anchors=[f"anchor {GITHUB}"], source_confidence=0.5, now="2026-01-01",
    )
    assert AWS not in repr(params) and GITHUB not in repr(params)


def test_todo_code_ref_is_scrubbed() -> None:
    repo = TodoRepository(_neo4j())
    try:
        repo.create_todo(content="x", code_ref=f"src/{GITHUB}.py:3")
    except Exception:
        pass
    assert GITHUB not in _seen(repo.neo4j)


def test_signature_without_quotes_is_scrubbed_and_refuse_is_honoured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert GITHUB not in _scrub_signature(f"def f(token={GITHUB})")
    monkeypatch.setenv("MENHIR_SECRET_POLICY", "refuse")
    with pytest.raises(SecretRefused):
        _scrub_signature(f"def f(token={GITHUB})")


def test_structure_row_descriptions_are_scrubbed() -> None:
    from menhir.infrastructure.structure_queries_writes import _scrub_row_content

    rows = _scrub_row_content([{"content": f"docstring {AWS}", "name": "n"}])
    assert AWS not in repr(rows) and rows[0]["name"] == "n"


def test_lab_run_payloads_are_scrubbed_before_storage() -> None:
    from menhir.infrastructure.telemetry.event_store_lab_runs import _scrub_lab_payloads

    scrubbed = _scrub_lab_payloads({"query": f"q {AWS}"}, {"arms": [{"results": [GITHUB]}]})
    assert scrubbed is not None
    assert AWS not in repr(scrubbed) and GITHUB not in repr(scrubbed)


# --- Entry-point counterexamples: each drives a function that exists on the base commit. ---


def _entity_row(**kw: object) -> dict[str, object]:
    return {"structure_project": "p", "structure_path": "a.py", "name": "n", "content": "c", **kw}


def test_structure_batch_writers_scrub_content_through_the_real_writer() -> None:
    from menhir.infrastructure.structure_queries import StructureGraphWriter

    for method in ("_merge_entities_batch", "_merge_symbols_batch"):
        neo4j = _neo4j()
        writer = StructureGraphWriter(neo4j=neo4j)
        getattr(writer, method)([_entity_row(content=f"docstring {AWS}")])
        assert AWS not in _seen(neo4j), method


def test_structure_merge_entity_scrubs_content_and_indexed_description() -> None:
    from menhir.infrastructure.structure_queries import StructureGraphWriter

    neo4j = _neo4j()
    StructureGraphWriter(neo4j=neo4j)._merge_entity(
        structure_project="p", structure_path="a.md", structure_role="document", name="n",
        content=f"body {AWS}", session_id="s", user_id="u", now="2026-01-01",
        extra={"indexed_description": f"desc {GITHUB}"},
    )
    seen = _seen(neo4j)
    assert AWS not in seen and GITHUB not in seen


def test_work_artifact_create_scrubs_free_text_and_code_refs() -> None:
    from menhir.domain.work_artifact import ArtifactType
    from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

    neo4j = _neo4j()
    try:
        WorkArtifactRepository(neo4j).create_artifact(
            artifact_type=ArtifactType.PLAN, title=f"plan {AWS}", status_raw=f"raw {GITHUB}",
            status_unresolved_reason=f"why {AWS}", code_refs=f"src/{GITHUB}.py:3",
        )
    except Exception:  # noqa: BLE001 - only the values handed to the driver matter here
        pass
    seen = _seen(neo4j)
    assert AWS not in seen and GITHUB not in seen


def test_falkor_todo_create_scrubs_code_ref() -> None:
    from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository

    repo = MagicMock()
    repo.execute.return_value = []
    try:
        FalkorTodoRepository(repo).create_todo(content="x", code_ref=f"src/{GITHUB}.py:3")
    except Exception:  # noqa: BLE001
        pass
    seen = " ".join(repr(c.args[1:]) + repr(c.kwargs) for c in repo.execute.call_args_list)
    assert seen and GITHUB not in seen


def _lab_rows(db_path, table: str) -> str:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        return repr(conn.execute(f"SELECT * FROM {table}").fetchall())  # noqa: S608 - fixed names


def test_unverified_recall_lab_run_never_opens_storage_even_when_revealed(tmp_path, monkeypatch) -> None:
    from menhir.infrastructure.telemetry import event_store_lab_runs
    from menhir.infrastructure.telemetry.store import McpTelemetryStore

    db = tmp_path / "t.db"
    store = McpTelemetryStore(db_path=db)

    def storage_not_allowed() -> None:
        pytest.fail("Unverified Recall Lab run touched storage")

    def scrub_not_allowed(*_args) -> None:
        pytest.fail("Unverified Recall Lab run inspected payloads for storage")

    monkeypatch.setattr(event_store_lab_runs, "_scrub_lab_payloads", scrub_not_allowed)
    monkeypatch.setattr(store, "_ensure_ready", storage_not_allowed)
    monkeypatch.setattr(store, "_connect", storage_not_allowed)
    run_id = store.record_recall_lab_run(
        request_payload={"query": f"find {AWS}", "judge": False, "reveal": True, "namespace": "FixtureTeam"},
        result_payload={
            "query": f"find {AWS}", "namespace": "FixtureTeam", "arms": [{"id": "a", "results": [{"c": GITHUB}]}],
        },
    )
    assert run_id is None
    assert not db.exists()


def test_extraction_lab_run_is_stored_redacted(tmp_path) -> None:
    from menhir.infrastructure.telemetry.store import McpTelemetryStore

    db = tmp_path / "t.db"
    run_id = McpTelemetryStore(db_path=db).record_extraction_lab_run(
        request_payload={"current_message": f"msg {AWS}"},
        result_payload={"current_message": f"msg {AWS}", "arms": [{"id": "a", "error": GITHUB}]},
        namespace="ns",
    )
    assert run_id is not None
    stored = _lab_rows(db, "extraction_lab_runs")
    assert AWS not in stored and GITHUB not in stored


def test_ingest_document_excerpt_scrubs_a_credential_cut_by_the_2000_char_boundary(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from menhir.core.backend_runtime_data_ops_ingest import IngestScanMixin

    doc = tmp_path / "d.md"
    doc.write_text("a" * 1995 + GITHUB + " tail", encoding="utf-8")
    monkeypatch.setattr(
        "menhir.core.ingest_guard.ensure_ingest_path_allowed", lambda path, tier=None: Path(path)
    )
    monkeypatch.setattr("menhir.services.remote_projects.refuse_if_remote", lambda *a, **k: None)
    monkeypatch.setattr(
        "menhir.services.project_identity_service.settle_project_identity",
        lambda *a, **k: (SimpleNamespace(project_id="p", generation=1), None),
    )

    class _Svc(IngestScanMixin):
        def __init__(self) -> None:
            self.built = SimpleNamespace(graph_adapter=MagicMock())

        async def _off_loop(self, fn, *args, **kwargs):
            return fn(*args, **kwargs)

    svc = _Svc()
    asyncio.run(svc.ingest_document(str(doc), project="p", session_id="s", user_id="u"))
    excerpt = svc.built.graph_adapter.write_document.call_args.args[1]
    assert "ghp_" not in excerpt and len(excerpt) <= 2100


def test_secrets_scan_exits_2_and_names_no_value_on_a_driver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from menhir.cli.secrets_cmd import secrets_app

    def boom(_settings):
        raise RuntimeError(f"bolt://u:{GITHUB}@host unreachable")

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda *a, **k: None)
    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store", boom)
    result = CliRunner().invoke(secrets_app, ["--namespace", "ns"])
    assert result.exit_code == 2
    assert GITHUB not in result.output and "RuntimeError" in result.output


def test_secrets_scan_exits_2_with_a_stop_the_server_hint_when_the_store_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from menhir.cli.secrets_cmd import secrets_app

    def busy(_settings):
        raise RuntimeError("store locked")

    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda *a, **k: None)
    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store", busy)
    monkeypatch.setattr("menhir.infrastructure.graph_backend.is_store_busy_error", lambda exc: True)
    result = CliRunner().invoke(secrets_app, ["--namespace", "ns"])
    assert result.exit_code == 2
    assert "running Menhir server" in result.output


def _promotion_stubs(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    from menhir.snapshot import promotion

    stubs: dict[str, object] = {
        "find_publishable_root": lambda *a, **k: None,
        "begin_root": lambda *a, **k: SimpleNamespace(root_id="r1"),
        "renew_root": lambda *a, **k: None,
        "complete_root": lambda *a, **k: None,
        "read_view": lambda *a, **k: SimpleNamespace(generation=1),
        "publish_root": lambda *a, **k: SimpleNamespace(generation=2),
        "restore_previous": lambda *a, **k: None,
        "mark_degraded": lambda *a, **k: None,
    }
    stubs.update(overrides)
    for name, value in stubs.items():
        monkeypatch.setattr(promotion, name, value)


def test_promotion_write_failure_log_has_no_traceback_or_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from menhir.snapshot.promotion import PromotionError, promote_snapshot

    _promotion_stubs(monkeypatch)

    def write(_root: str, _renew: object) -> None:
        raise RuntimeError(f"write failed {GITHUB}")

    with caplog.at_level(logging.DEBUG), pytest.raises(PromotionError):
        promote_snapshot(
            object(), project_id="p", view_key="v", snapshot_id="s", write_structure=write
        )
    assert GITHUB not in caplog.text and "RuntimeError" in caplog.text


def test_promotion_compensation_failure_log_has_no_traceback_or_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from menhir.snapshot.promotion import PromotionError, promote_snapshot

    def restore(*_a: object, **_k: object) -> None:
        raise RuntimeError(f"restore failed {GITHUB}")

    _promotion_stubs(
        monkeypatch,
        find_publishable_root=lambda *a, **k: SimpleNamespace(root_id="r1"),
        restore_previous=restore,
    )

    def verify(_root: str) -> None:
        raise RuntimeError("verify failed")

    with caplog.at_level(logging.DEBUG), pytest.raises(PromotionError):
        promote_snapshot(
            object(), project_id="p", view_key="v", snapshot_id="s",
            write_structure=lambda *_a: None, verify_after_flip=verify,
        )
    assert GITHUB not in caplog.text and "RuntimeError" in caplog.text


def test_idempotency_lookup_driver_error_is_sanitized() -> None:
    from menhir.services.ingest_intake import IngestStatus

    class _Svc(IngestIntakeMixin):
        def __init__(self) -> None:
            self.graph_adapter = MagicMock()
            self.graph_adapter.find_episode_by_ingest_key.side_effect = RuntimeError(
                f"bolt://user:{GITHUB}@db down"
            )

    session = SimpleNamespace(user_id="u", session_id="s")
    result = _Svc()._record_episode_for_enrichment(
        "content", session, "test", None, False, None, None, None, None, None, None, "k", False,
    )
    assert result.status is IngestStatus.FAILED
    assert GITHUB not in repr(result) and "RuntimeError" in (result.error or "")


def test_hook_failure_reason_has_class_name_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from typer.testing import CliRunner

    from menhir.cli import hook

    def boom(**_kw: object) -> None:
        raise RuntimeError(f"leaked {GITHUB}")

    monkeypatch.setattr(hook, "_run_prompt_impl", boom)
    result = CliRunner().invoke(hook.hook_app, ["run", "--event", "prompt"])
    assert GITHUB not in result.output + capsys.readouterr().err
    assert "RuntimeError" in result.output


@pytest.mark.asyncio
async def test_llm_failure_logs_carry_no_exception_text(caplog: pytest.LogCaptureFixture) -> None:
    from tests.test_llm_compression import _build_llm_adapter

    adapter = _build_llm_adapter()
    adapter.backend = SimpleNamespace(  # type: ignore[assignment]
        create_chat_completion=AsyncMock(side_effect=ValueError(f"provider echoed {GITHUB}"))
    )
    with caplog.at_level(logging.DEBUG):
        result = await adapter._chat_text(
            system_prompt="s", user_prompt="u", operation="op", max_tokens=5,
            temperature=0.0, max_retries=1, retry_sleep=AsyncMock(),
        )
    assert result is None
    assert "failed after 2 attempts" in caplog.text
    assert GITHUB not in caplog.text


@pytest.mark.asyncio
async def test_rederive_prompt_does_not_carry_current_fact() -> None:
    from tests.test_llm_compression import _build_llm_adapter

    adapter = _build_llm_adapter()
    chat = AsyncMock(return_value="UNSUPPORTED")
    adapter._chat_text = chat  # type: ignore[method-assign]
    await adapter.rederive_from_sources(
        kind="fact", name="rel", current_text="DELETED-SOURCE-FACT", sources=["kept"],
    )
    sent = repr(chat.call_args)
    assert "DELETED-SOURCE-FACT" not in sent and "current_fact" not in sent


def test_identity_gate_veto_log_has_no_entity_names(caplog: pytest.LogCaptureFixture) -> None:
    from menhir.infrastructure.graphiti_resolution_policy import MenhirIdentityGateHook

    ctx = SimpleNamespace(
        extracted_node=SimpleNamespace(name=f"Alice-{AWS}"),
        candidate_node=SimpleNamespace(name="Zed Qux"),
        edges=[],
        episode=SimpleNamespace(content=f"secret episode {GITHUB}"),
    )
    with caplog.at_level(logging.WARNING):
        asyncio.run(MenhirIdentityGateHook().evaluate_identity_gate(ctx))
    assert AWS not in caplog.text and GITHUB not in caplog.text and "VETO" in caplog.text


def test_scrubbing_backend_forwards_attribute_deletion() -> None:
    inner = SimpleNamespace()
    backend = ScrubbingBackend(inner)
    backend.new_attr = "x"
    del backend.new_attr
    assert not hasattr(inner, "new_attr")
