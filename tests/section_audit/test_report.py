"""Report rendering and impact contract tests (P2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ._factory import OTHER, OWNED, build_repo, commit_all, head_sha, run_git, stage, write_file
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.evidence import build_snapshot, load_records, validate_records
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import load_registry
from scripts.section_audit.report import build_impact, build_report, render_impact_text, render_markdown


def write_record(root: Path, unit_id: str = "S1.3.5", audits: list[str] | None = None) -> str:
    inv = build_inventory(root, ref=head_sha(root))
    record = build_snapshot(inv, load_registry(inv), unit_id, audits or ["A01"])
    record["reviewer"] = "Synthetic Reviewer"
    record["reviewed_at"] = "2026-12-11T09:30:00Z"
    record["verdicts"] = [
        {"audit": code, "verdict": "pass", "notes": "synthetic"} for code in record["audits"]
    ]
    rel = f".agent/audit/records/{record['review_uuid']}.json"
    from ._factory import save_json

    save_json(root, rel, record)
    stage(root, rel)
    commit_all(root, "evidence record")
    return str(record["review_uuid"])


def test_report_deterministic_and_counts(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root)
    inv = build_inventory(root)
    payload, diags = build_report(inv)
    assert diags == []
    assert payload is not None
    first = render_markdown(payload)
    second = render_markdown(payload)
    assert first == second
    assert "S1.3.5" in first
    assert payload["coverage"]["counts"]["records"] == 1
    assert payload["coverage"]["counts"]["current"] >= 1
    owned = {OWNED}
    assert payload["unassigned_paths"] == len(set(inv.source_python()) - owned) or payload["unassigned_paths"] > 0


def test_report_without_records_shows_never_reviewed(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    assert payload["coverage"]["counts"]["records"] == 0
    assert payload["coverage"]["counts"]["never_reviewed"] > 0
    markdown = render_markdown(payload)
    assert "E01" in markdown
    assert "never_reviewed" in markdown


def test_report_cli_json_and_markdown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "report", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["coverage"]["units"]) == 2
    assert cli_main(["--root", str(root), "report", "--format", "markdown"]) == 0
    assert "Section audit coverage report" in capsys.readouterr().out


def test_impact_missing_base_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "impact", "--base", "no-such-ref-xyz", "--head", "HEAD"]) == 2
    assert "error:" in capsys.readouterr().err


def test_impact_historical_deletion(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    run_git(root, "rm", "-q", OTHER)
    commit_all(root, "delete watched file")
    impact = build_impact(root, base, head_sha(root))
    assert OTHER in impact["deleted"]
    assert "S1.3.5" in {u["id"] for u in impact["affected_units"]}
    text = render_impact_text(impact)
    assert OTHER in text


def test_impact_deterministic(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_file(root, OWNED, '"""Owned v2."""\n\ndef run_owned() -> int:\n    return 3\n')
    stage(root, OWNED)
    commit_all(root, "change owned")
    first = build_impact(root, base, head_sha(root))
    second = build_impact(root, base, head_sha(root))
    assert first == second
    assert render_impact_text(first) == render_impact_text(second)


def test_malformed_record_blocks_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    record_uuid = write_record(root)
    rel = f".agent/audit/records/{record_uuid}.json"
    from ._factory import load_json, save_json

    record = load_json(root, rel)
    record["bogus"] = True
    save_json(root, rel, record)
    stage(root, rel)
    assert cli_main(["--root", str(root), "report", "--format", "json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is False
    assert any(d["value"] == "bogus" for d in payload["diagnostics"])
    # The records themselves still load for inspection by UUID.
    loaded = load_records(build_inventory(root))
    assert any(r.data and r.data.get("review_uuid") == record_uuid for r in loaded.records)
    assert validate_records(build_inventory(root), load_registry(build_inventory(root)), loaded)
