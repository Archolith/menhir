"""Exercise optional evidence through the public MCP endpoint."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.mcp.tools.recall import impact_providers as providers
from tests.test_query_structure_tool import _make_tool

SHA = "a" * 40
ENTRY = {"type": "menhir_audit", "enabled": True, "snapshot": "links.json"}


def query(**overrides) -> str:
    meta = {"name": "sample", "files_indexed": 2, "indexed_commit": SHA, "indexed_dirty": False, **overrides}
    backend = MagicMock()
    radius = {
        "changed": ["a.py"],
        "directly_affected": [],
        "transitively_affected": [],
        "affected_tests": [],
        "cross_project_refs": [],
    }
    backend.query_structure = AsyncMock(side_effect=[[meta], radius, [meta]])
    result = asyncio.run(_make_tool(backend).endpoint(query_type="blast_radius", project="sample", path="./a.py"))
    assert backend.query_structure.await_count == 3
    assert "Blast radius for sample" in result
    return result


def configure(tmp_path, monkeypatch, entries, project="sample") -> None:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    (tmp_path / "impact-providers.json").write_text(json.dumps({"projects": {project: entries}}))


def snapshot(tmp_path, files) -> None:
    data = {"schema": 1, "revision": SHA, "files": files}
    (tmp_path / "links.json").write_text(json.dumps(data))


def test_explicit_opt_in_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    baseline = query()
    assert "menhir_audit" not in baseline
    for project, entries in [
        ("elsewhere", [ENTRY]),
        ("sample", [dict(ENTRY, enabled=False), {"type": "menhir_audit"}]),
    ]:
        directory = tmp_path / project
        directory.mkdir()
        configure(directory, monkeypatch, entries, project)
        assert query() == baseline


def test_empty_absent_and_stale_are_distinct(tmp_path, monkeypatch) -> None:
    configure(tmp_path, monkeypatch, [ENTRY])
    snapshot(tmp_path, {"a.py": {}})
    assert "complete (no declared links)" in query()
    snapshot(tmp_path, {})
    assert "partial (1 paths absent)" in query()
    snapshot(tmp_path, {"a.py": {"S1.2.3": ["owns", "tests"]}})
    assert "S1.2.3 (owns, tests)" in query()
    stale = query(indexed_commit="b" * 40)
    assert "stale snapshot" in stale and "S1.2.3" not in stale
    for meta in ({"indexed_dirty": True}, {"indexed_commit": ""}, {"folders_pending": 1}, {"partial_index": True}):
        assert "unverified index" in query(**meta)


@pytest.mark.parametrize("name", ["../secret.json", "missing.json", "invalid.json"])
def test_failure_isolated_from_second_provider(tmp_path, monkeypatch, name) -> None:
    class Other:
        capabilities = "other links"

        def inspect(self, request):
            assert request.paths == ("a.py",)
            return providers.ImpactReport("complete", ("independent evidence",))

    monkeypatch.setitem(providers.PROVIDERS, "other", lambda *_: Other())
    configure(tmp_path, monkeypatch, [dict(ENTRY, snapshot=name), {"type": "other", "enabled": True}])
    (tmp_path / "invalid.json").write_text("secret text")
    result = query()
    assert "menhir_audit: unavailable" in result and "independent evidence" in result
    assert name not in result and "secret text" not in result


def test_bounded_and_validated_output(tmp_path, monkeypatch) -> None:
    configure(tmp_path, monkeypatch, [ENTRY])
    snapshot(tmp_path, {"a.py": {f"S1.2.{i}": ["owns"] for i in range(30)}})
    assert "partial (link limit)" in query()
    snapshot(tmp_path, {"a.py": {"S1.2.3": ["arbitrary text"]}})
    assert "menhir_audit: unavailable" in query()
