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
def test_s434_audit_readonly_scope_and_relocate_rejects_noop_move() -> None:
    """S4.3.4 F17/F21: audit tool uses menhir:read; relocate refuses identical old_path/new_path."""
    from menhir.mcp.contracts import McpToolRefusal
    from menhir.mcp.tools.ops.audit_artifact_corpus import AuditArtifactCorpusTool
    from menhir.mcp.tools.ops.relocate_artifact_source import RelocateArtifactSourceTool

    assert AuditArtifactCorpusTool.read_only_hint is True
    assert AuditArtifactCorpusTool.oauth_scopes == ("menhir:read",)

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
