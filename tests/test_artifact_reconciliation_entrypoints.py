"""Repository identity is explicit at every reconciliation entry point."""

from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from menhir.cli.artifacts import artifacts_app
from menhir.core.runtime import _run_startup_artifact_reconcile
from menhir.mcp.tools.ops.audit_artifact_corpus import audit_artifact_corpus
from menhir.services.artifact_reconciliation_service import CorpusRootUnavailableError


@pytest.mark.unit
@pytest.mark.parametrize("command", ["audit", "reconcile"])
def test_graph_backed_cli_commands_require_repository(command: str) -> None:
    result = CliRunner().invoke(artifacts_app, [command, "--repo", "."])
    assert result.exit_code == 2
    assert "repository" in result.output.lower()


@pytest.mark.unit
def test_audit_cli_emits_no_digest_for_an_unavailable_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Service:
        def audit(self, *_args, **_kwargs):
            raise CorpusRootUnavailableError("corpus root is unavailable: missing")

    monkeypatch.setattr("menhir.cli.artifacts._service", lambda _ctx: _Service())
    result = CliRunner().invoke(
        artifacts_app,
        ["audit", "--repository", "t", "--repo", "missing", "--json"],
    )

    assert result.exit_code == 3
    assert "corpus_root_unavailable" in result.output
    assert "plan_digest" not in result.output


@pytest.mark.unit
@pytest.mark.parametrize("as_json", [False, True])
def test_validate_cli_rejects_an_absent_root(tmp_path, as_json: bool) -> None:
    missing = tmp_path / "missing"
    args = ["validate", str(missing)]
    if as_json:
        args.append("--json")
    result = CliRunner().invoke(artifacts_app, args)

    assert result.exit_code == 3
    if as_json:
        payload = json.loads(result.stdout)
        assert payload["error"] == "corpus_root_unavailable"
        assert "checked" not in payload
    else:
        assert "unavailable" in result.output.lower()
        assert "validated" not in result.output


@pytest.mark.unit
def test_validate_cli_rejects_a_file_root(tmp_path) -> None:
    not_a_dir = tmp_path / "artifact.md"
    not_a_dir.write_text("# title\n", encoding="utf-8")
    result = CliRunner().invoke(artifacts_app, ["validate", str(not_a_dir)])

    assert result.exit_code == 3
    assert "not a directory" in result.output
    assert "validated" not in result.output


@pytest.mark.unit
def test_validate_cli_accepts_an_empty_readable_root(tmp_path) -> None:
    result = CliRunner().invoke(artifacts_app, ["validate", str(tmp_path)])

    assert result.exit_code == 0
    assert "validated  : 0 records" in result.output


@pytest.mark.unit
def test_prepare_cli_is_read_only_without_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Service:
        def source_preflight(self):
            return {"sources": 112}

        def prepare_sources(self, **kwargs):
            raise AssertionError("dry-run preparation must not write")

    monkeypatch.setattr("menhir.cli.artifacts._service", lambda _ctx: _Service())
    result = CliRunner().invoke(artifacts_app, ["prepare"])

    assert result.exit_code == 0
    assert "DRY RUN -- nothing written" in result.output
    assert "--expected-source-count 112" in result.output


@pytest.mark.unit
def test_prepare_cli_requires_owner_approved_source_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Service:
        def source_preflight(self):
            return {"sources": 112}

    monkeypatch.setattr("menhir.cli.artifacts._service", lambda _ctx: _Service())
    result = CliRunner().invoke(artifacts_app, ["prepare", "--apply"])

    assert result.exit_code == 2
    assert "requires --expected-source-count" in result.output


@pytest.mark.unit
def test_manual_unscoped_adoption_requires_repository() -> None:
    result = CliRunner().invoke(
        artifacts_app,
        ["adopt-repository", "source-1", ".agent/plans/a.md"],
    )
    assert result.exit_code == 2
    assert "repository" in result.output.lower()


@pytest.mark.unit
def test_mcp_audit_requires_repository_argument() -> None:
    parameter = inspect.signature(audit_artifact_corpus).parameters["repository"]
    assert parameter.default is inspect.Parameter.empty


@pytest.mark.unit
def test_startup_reconciliation_skips_without_repository_identity(tmp_path) -> None:
    class _Adapter:
        called = False

        def fetch_artifact_corpus_audit(self, **kwargs):
            self.called = True
            raise AssertionError("startup must not audit without repository identity")

    adapter = _Adapter()
    settings = SimpleNamespace(
        artifact_reconcile_mode="audit",
        artifact_reconcile_repo=str(tmp_path),
        artifact_reconcile_repository="",
    )
    asyncio.run(
        _run_startup_artifact_reconcile(
            SimpleNamespace(graph_adapter=adapter), settings
        )
    )
    assert adapter.called is False


@pytest.mark.unit
def test_startup_audit_passes_explicit_repository_identity(tmp_path) -> None:
    class _Adapter:
        kwargs = None

        def fetch_artifact_corpus_audit(self, **kwargs):
            self.kwargs = kwargs
            return {
                "counts": {"entries": 0, "sources": 0, "by_kind": {}},
                "plan_digest": "digest",
            }

    adapter = _Adapter()
    settings = SimpleNamespace(
        artifact_reconcile_mode="audit",
        artifact_reconcile_repo=str(tmp_path),
        artifact_reconcile_repository="menhir",
    )
    asyncio.run(
        _run_startup_artifact_reconcile(
            SimpleNamespace(graph_adapter=adapter), settings
        )
    )
    assert adapter.kwargs == {
        "repo_path": str(tmp_path),
        "repository": "menhir",
    }


@pytest.mark.unit
def test_startup_safe_apply_runs_even_when_the_ledger_has_no_drift(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied: dict = {}

    class _Service:
        def __init__(self, repository):
            applied["repository"] = repository

        def apply(self, repo_path, **kwargs):
            applied.update({"repo_path": repo_path, **kwargs})
            return SimpleNamespace(
                applied=[], skipped=[], conflicted=[], refused_reason=None
            )

    monkeypatch.setattr(
        "menhir.services.artifact_reconciliation_service.ArtifactReconciliationService",
        _Service,
    )

    class _Adapter:
        _work_artifacts = object()

        def fetch_artifact_corpus_audit(self, **kwargs):
            return {
                "counts": {"entries": 1, "sources": 1, "by_kind": {"NOOP": 1}},
                "plan_digest": "digest",
            }

    settings = SimpleNamespace(
        artifact_reconcile_mode="safe_apply",
        artifact_reconcile_repo=str(tmp_path),
        artifact_reconcile_repository="menhir",
    )
    asyncio.run(
        _run_startup_artifact_reconcile(
            SimpleNamespace(graph_adapter=_Adapter()), settings
        )
    )
    assert applied["expected_digest"] == "digest"
    assert applied["repository"] == "menhir"
    assert applied["allow_new_repository"] is False


@pytest.mark.unit
def test_s433_metadata_list_values_empty_frontmatter_and_route_order() -> None:
    """S4.3.3 F01/F02/F08: reject list-valued scalar fields, detect empty frontmatter, sort routes."""
    from menhir.domain.artifact_reconciliation_metadata import read_document_metadata
    from menhir.domain.artifact_reconciliation_routing import CORPUS_ROUTES

    meta_lists = read_document_metadata(
        "---\nartifact_type: [plan, review]\nartifact_status: [ACTIVE, CLOSED]\nartifact_schema: [1, 2]\n---\n# Title\n"
    )
    assert "unknown_artifact_type" in meta_lists.errors
    assert "status_invalid_for_type" in meta_lists.errors
    assert "invalid_artifact_schema" in meta_lists.errors
    assert meta_lists.artifact_type is None
    assert meta_lists.artifact_status is None
    assert meta_lists.schema is None

    empty_fm = read_document_metadata("---\n---\n# Title\n")
    assert empty_fm.has_frontmatter is True

    lengths = [len(r.directory) for r in CORPUS_ROUTES]
    assert lengths == sorted(lengths, reverse=True)


@pytest.mark.unit
def test_s434_relocate_rejects_noop_move() -> None:
    """S4.3.4 F21: relocate refuses identical old_path/new_path."""
    from menhir.mcp.contracts import McpToolRefusal
    from menhir.mcp.tools.ops.relocate_artifact_source import RelocateArtifactSourceTool

    tool = RelocateArtifactSourceTool()
    with pytest.raises(McpToolRefusal) as exc_info:
        asyncio.run(
            tool.endpoint(
                artifact_uuid="a1",
                old_path=".agent/plans/a.md",
                new_path=".agent/plans/a.md",
            )
        )
    assert exc_info.value.code == "invalid_argument"


@pytest.mark.unit
def test_group4_apply_one_exception_recorded_as_skipped_and_falkor_constraint_detected(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """S4.3.4 F05 & S4.3.2 F06: _apply_one errors are skipped (blocking cursor, CLI exits non-zero) and Falkor recognizes constraint errors."""
    from menhir.domain.artifact_reconciliation import (
        ActionKind,
        MatchBasis,
        ReconciliationAction,
        ReconciliationReport,
    )
    from menhir.infrastructure.falkor_backend.todos_and_artifacts_work import (
        FalkorWorkArtifactRepository,
    )
    from menhir.services.artifact_reconciliation_service import ArtifactReconciliationService

    class ResponseError(Exception):
        pass

    repo = FalkorWorkArtifactRepository(SimpleNamespace())
    assert repo._is_constraint_error(ResponseError("Node already exists with unique constraint")) is True
    assert repo._is_constraint_error(ResponseError("syntax error")) is False
    assert repo._is_constraint_error(RuntimeError("unique constraint")) is False

    # Real ArtifactReconciliationService.apply loop with _apply_one raising on the first action
    action_fail = ReconciliationAction(
        kind=ActionKind.RELOCATE_SOURCE,
        basis=MatchBasis.GIT_RENAME,
        path=".agent/plans/a.md",
        old_path=".agent/plans/a0.md",
        artifact_uuid="a1",
        source_uuid="s1",
    )
    action_ok = ReconciliationAction(
        kind=ActionKind.RELOCATE_SOURCE,
        basis=MatchBasis.GIT_RENAME,
        path=".agent/plans/b.md",
        old_path=".agent/plans/b0.md",
        artifact_uuid="a2",
        source_uuid="s2",
    )
    report = ReconciliationReport(
        repository="menhir",
        observed_commit="abc123",
        cursor_commit="old000",
        evidence_from_commit="old000",
        evidence_base_valid=True,
        plan_digest="dig-1",
        counts={"entries": 2, "sources": 2},
        actions=(action_fail, action_ok),
        contradictions=(),
    )
    svc = ArtifactReconciliationService(
        SimpleNamespace(
            get_artifact_reconciliation_cursor=lambda **_k: "old000",
        )
    )
    monkeypatch.setattr(svc, "audit", lambda *_a, **_k: report)

    def _flaky_apply(action, **_kw):
        if action.artifact_uuid == "a1":
            raise RuntimeError("transient db blip")
        return {"applied": True}

    monkeypatch.setattr(svc, "_apply_one", _flaky_apply)
    res = svc.apply(tmp_path, expected_digest="dig-1", repository="menhir")
    assert len(res.applied) == 1
    assert len(res.skipped) == 1
    assert res.skipped[0]["outcome"]["reason"] == "apply_error:RuntimeError"
    assert res.cursor_advanced is False
    assert res.cursor_reason == "writes_skipped"

    # CLI exits non-zero when apply_error is present in result.skipped
    monkeypatch.setattr("menhir.cli.artifacts._service", lambda _ctx: svc)
    cli_res = CliRunner().invoke(
        artifacts_app,
        ["reconcile", "--repository", "menhir", "--repo", str(tmp_path), "--apply", "--plan-digest", "dig-1"],
    )
    assert cli_res.exit_code != 0


@pytest.mark.unit
def test_group4_audit_guards_bad_conflict_limit_and_reports_contradictions_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S4.3.4 F15: non-int conflict_limit falls back safely and contradictions_truncated is surfaced."""
    from unittest.mock import AsyncMock

    from menhir.infrastructure.memory_graph_adapter_work_artifacts import WorkArtifactsMixin
    from menhir.mcp.tools.ops.audit_artifact_corpus import AuditArtifactCorpusTool

    class _Item:
        def __init__(self, label: str) -> None:
            self.label = label

        def as_dict(self) -> dict[str, str]:
            return {"reason": self.label, "status": "ACTIVE", "path": ".agent/plans/a.md"}

    fake_report = SimpleNamespace(
        repository="menhir",
        observed_commit="abc123",
        cursor_commit=None,
        evidence_from_commit=None,
        evidence_base_valid=True,
        plan_digest="dig",
        counts={"entries": 2, "sources": 2},
        conflicts=[],
        contradictions=[_Item("c1"), _Item("c2"), _Item("c3")],
    )

    class _FakeService:
        def __init__(self, _repo) -> None:
            pass

        def audit(self, *_a, **_k):
            return fake_report

    monkeypatch.setattr(
        "menhir.services.artifact_reconciliation_service.ArtifactReconciliationService",
        _FakeService,
    )

    class _Adapter(WorkArtifactsMixin):
        def __init__(self) -> None:
            self._work_artifacts = object()

    # Non-int / bool conflict_limit does not raise
    out_bad = _Adapter().fetch_artifact_corpus_audit(
        repo_path=".", repository="menhir", conflict_limit="not-a-number"  # type: ignore[arg-type]
    )
    assert out_bad["contradictions_truncated"] == 0

    out_capped = _Adapter().fetch_artifact_corpus_audit(
        repo_path=".", repository="menhir", conflict_limit=1
    )
    assert len(out_capped["contradictions"]) == 1
    assert out_capped["contradictions_truncated"] == 2

    tool = AuditArtifactCorpusTool()
    tool.get_backend = lambda: SimpleNamespace(
        fetch_artifact_corpus_audit=AsyncMock(return_value=out_capped)
    )
    rendered = asyncio.run(tool.endpoint(repo_path=".", repository="menhir"))
    assert "... 2 more" in rendered
