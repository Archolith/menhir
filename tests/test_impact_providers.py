"""Exercise optional evidence through the public MCP endpoint."""

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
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


def test_refresh_even_with_identical_metadata_and_no_stale_fallback(tmp_path, monkeypatch) -> None:
    configure(tmp_path, monkeypatch, [ENTRY])
    path = tmp_path / "links.json"
    snapshot(tmp_path, {"a.py": {"S1.1.1": ["owns"]}})
    stamp = path.stat()
    assert "S1.1.1" in query()
    snapshot(tmp_path, {"a.py": {"S1.1.2": ["owns"]}})
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert path.stat().st_size == stamp.st_size
    assert "S1.1.2" in query()
    replacement = tmp_path / "new.json"
    replacement.write_bytes(path.read_bytes().replace(b"S1.1.2", b"S1.1.3"))
    replacement.replace(path)
    assert "S1.1.3" in query()
    path.write_text("{")
    assert "menhir_audit: unavailable" in query()
    path.unlink()
    assert "menhir_audit: unavailable" in query()


def test_concurrent_reads_share_decode_and_large_snapshots_bypass_cache(tmp_path, monkeypatch) -> None:
    path = tmp_path / "links.json"
    snapshot(tmp_path, {"a.py": {"S8.8.8": ["owns"]}})
    provider = providers.AuditProvider(tmp_path, ENTRY)
    request = providers.ImpactRequest("sample", ("a.py",), SHA, True)
    loads = MagicMock(wraps=json.loads)
    monkeypatch.setattr(providers.json, "loads", loads)
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(provider.inspect, [request] * 12))
    assert all(report.status == "complete" for report in reports)
    assert loads.call_count == 1
    path.write_bytes(path.read_bytes() + b" " * (1024 * 1024))
    assert provider.inspect(request) == provider.inspect(request) == reports[0]
    assert loads.call_count == 3
    for unit in ("S8.8.9", "S8.8.10", "S8.8.8"):
        snapshot(tmp_path, {"a.py": {unit: ["owns"]}})
        assert unit in provider.inspect(request).details[0]
    assert loads.call_count == 6


def test_cached_snapshot_cannot_bypass_symlink_rejection(tmp_path, monkeypatch) -> None:
    configure(tmp_path, monkeypatch, [ENTRY])
    snapshot(tmp_path, {"a.py": {}})
    assert "complete (no declared links)" in query()
    path = tmp_path / "links.json"
    target = path.rename(tmp_path / "original.json")
    try:
        path.symlink_to(target)
    except OSError:
        # On Windows without symlink privileges, simulate the link detection
        # on an otherwise readable file with exactly the cached bytes.
        target.rename(path)
        original = type(path).is_symlink
        monkeypatch.setattr(type(path), "is_symlink", lambda p: p == path or original(p))
    assert "menhir_audit: unavailable" in query()
