"""Evidence record, snapshot and staleness tests over synthetic histories (P2)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ._factory import OTHER, OWNED, ROOT, build_repo, commit_all, head_sha, load_json, run_git, save_json, stage, write_file
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.evidence import build_snapshot, compute_coverage, load_records, validate_records
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import load_registry
from scripts.section_audit.report import build_impact, build_report

REVIEWER = "Synthetic Reviewer"
REVIEWED_AT = "2026-12-11T09:30:00Z"


def write_record(
    root: Path,
    unit_id: str,
    audits: list[str],
    *,
    reviewed_commit: str | None = None,
    verdict: str = "pass",
    findings: list[dict[str, Any]] | None = None,
    findings_for: Callable[[str], list[dict[str, Any]]] | None = None,
    prior: str | None = None,
    supersedes: str | None = None,
    commit: bool = True,
) -> tuple[str, dict[str, Any]]:
    inv = build_inventory(root, ref=reviewed_commit or head_sha(root))
    record = build_snapshot(inv, load_registry(inv), unit_id, audits)
    record["reviewer"] = REVIEWER
    record["reviewed_at"] = REVIEWED_AT
    record["verdicts"] = [
        {"audit": code, "verdict": verdict, "notes": "synthetic"} for code in audits
    ]
    if findings_for is not None:
        record["findings"] = findings_for(str(record["review_uuid"]))
    elif findings is not None:
        record["findings"] = findings
    record["prior_review_uuid"] = prior
    record["supersedes_review_uuid"] = supersedes
    rel = f".agent/audit/records/{record['review_uuid']}.json"
    save_json(root, rel, record)
    stage(root, rel)
    if commit:
        commit_all(root, f"evidence record {record['review_uuid']}")
    return str(record["review_uuid"]), record


def coverage_for(root: Path) -> dict[str, Any]:
    inv = build_inventory(root)
    registry = load_registry(inv)
    loaded = load_records(inv)
    diags = validate_records(inv, registry, loaded)
    assert diags == [], [d.line() for d in diags]
    return compute_coverage(inv, registry, loaded)


def cell_for(coverage: dict[str, Any], unit_id: str, audit: str) -> dict[str, Any]:
    for unit in coverage["units"]:
        if unit["id"] == unit_id:
            for cell in unit["cells"]:
                if cell["audit"] == audit:
                    return cell
    raise AssertionError(f"no cell {unit_id}/{audit}")


def test_snapshot_template_shape_and_blobs(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    head = head_sha(root)
    inv = build_inventory(root, ref=head)
    record = build_snapshot(inv, load_registry(inv), "S1.3.5", ["A01"])
    assert record["unit"] == "S1.3.5"
    assert record["reviewed_commit"] == head
    assert record["method_version"] == 1
    files = {f["path"]: f["blob"] for f in record["evidence"]["files"]}
    for path in (OWNED, OTHER, "tests/test_owned.py"):
        assert files[path] == inv.blobs[path]
    assert len(str(record["evidence"]["unit_definition_digest"])) == 64
    assert record["evidence"]["observed_callers"] == [OTHER]
    assert record["verdicts"] == [{"audit": "A01", "verdict": "not_run", "notes": ""}]


def test_coverage_current_after_record(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    coverage = coverage_for(root)
    assert cell_for(coverage, "S1.3.5", "A01")["state"] == "current"
    assert cell_for(coverage, "S1.3.5", "A02")["state"] == "justified_na"
    assert cell_for(coverage, "S3.5.1", "A02")["state"] == "never_reviewed"


def test_watched_change_stales_only_affected_cell(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    write_record(root, "S3.5.1", ["A02"])
    write_file(root, OTHER, '"""Changed watched module."""\n\nfrom menhir.services.owned import run_owned\n\ndef helper() -> int:\n    return run_owned() + 1\n')
    stage(root, OTHER)
    commit_all(root, "change watched file")
    coverage = coverage_for(root)
    stale = cell_for(coverage, "S1.3.5", "A01")
    assert stale["state"] == "stale"
    assert any(OTHER in reason for reason in stale["reasons"])
    assert cell_for(coverage, "S3.5.1", "A02")["state"] == "current"


def test_partial_rerun_leaves_other_cells(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    first_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    write_file(root, OWNED, '"""Owned v2."""\n\ndef run_owned() -> int:\n    return 3\n\nclass Worker:\n    def run(self) -> int:\n        return 2\n')
    stage(root, OWNED)
    commit_all(root, "change owned file")
    assert cell_for(coverage_for(root), "S1.3.5", "A01")["state"] == "stale"
    second_uuid, _ = write_record(root, "S1.3.5", ["A01"], prior=first_uuid, supersedes=first_uuid)
    coverage = coverage_for(root)
    cell = cell_for(coverage, "S1.3.5", "A01")
    assert cell["state"] == "current"
    assert cell["review_uuid"] == second_uuid
    assert cell_for(coverage, "S1.3.5", "A02")["state"] == "justified_na"


def test_competing_records_are_unknown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"], commit=True)
    write_record(root, "S1.3.5", ["A01"], commit=True)
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "unknown"
    assert any("competing" in reason for reason in cell["reasons"])


def test_stale_finding_stays_open_then_resolution_appends(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    origin_uuid, origin_record = write_record(
        root,
        "S1.3.5",
        ["A01"],
        verdict="fail",
        findings_for=lambda u: [
            {
                "finding_id": f"{u}/F01",
                "audit": "A01",
                "status": "open",
                "summary": "synthetic defect",
                "resolution_review_uuid": None,
            }
        ],
    )
    origin_path = root / f".agent/audit/records/{origin_uuid}.json"
    origin_bytes = origin_path.read_bytes()
    write_file(root, OTHER, '"""Changed after review."""\n\nfrom menhir.services.owned import run_owned\n')
    stage(root, OTHER)
    commit_all(root, "change after review")
    coverage = coverage_for(root)
    assert cell_for(coverage, "S1.3.5", "A01")["state"] == "stale"
    findings = {f["finding_id"]: f for f in coverage["findings"]}
    finding = findings[f"{origin_uuid}/F01"]
    assert finding["status"] == "open"
    assert finding["origin_state"] == "stale"

    write_record(
        root,
        "S1.3.5",
        ["A01"],
        findings_for=lambda u: [
            {
                "finding_id": f"{origin_uuid}/F01",
                "audit": "A01",
                "status": "resolved",
                "summary": "synthetic defect",
                "resolution_review_uuid": u,
            }
        ],
        prior=origin_uuid,
        supersedes=origin_uuid,
    )
    coverage = coverage_for(root)
    findings = {f["finding_id"]: f for f in coverage["findings"]}
    assert findings[f"{origin_uuid}/F01"]["status"] == "resolved"
    assert origin_path.read_bytes() == origin_bytes


def test_pure_rename_visible_in_impact_and_stale(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_record(root, "S1.3.5", ["A01"])
    head_after_record = head_sha(root)
    run_git(root, "mv", OTHER, "src/menhir/services/renamed.py")
    commit_all(root, "rename watched file")
    impact = build_impact(root, head_after_record, head_sha(root))
    assert impact["renames"]
    assert impact["renames"][0]["from"] == OTHER
    assert "S1.3.5" in {u["id"] for u in impact["affected_units"]}
    assert cell_for(coverage_for(root), "S1.3.5", "A01")["state"] == "stale"
    assert base != head_after_record


def test_unrelated_doc_edit_keeps_current(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    write_file(root, "docs/note.md", "# unrelated\n")
    stage(root, "docs/note.md")
    commit_all(root, "docs only")
    assert cell_for(coverage_for(root), "S1.3.5", "A01")["state"] == "current"


def test_new_caller_stales_and_impacts(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    base = head_sha(root)
    rel = "src/menhir/services/new_caller.py"
    write_file(root, rel, "from menhir.services.owned import run_owned\n")
    stage(root, rel)
    commit_all(root, "add caller")
    impact = build_impact(root, base, head_sha(root))
    assert {"unit": "S1.3.5", "owned_path": OWNED, "caller": rel} in impact["new_callers"]
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "stale"
    assert any(f"new caller: {rel}" in reason for reason in cell["reasons"])


def test_missing_reviewed_commit_is_unknown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"
    record = load_json(root, rel)
    record["reviewed_commit"] = "f" * 40
    save_json(root, rel, record)
    stage(root, rel)
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "unknown"
    assert any("unavailable" in reason for reason in cell["reasons"])


def test_archived_record_lookup_by_uuid(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    (root / ".agent/audit/records/archive").mkdir(parents=True, exist_ok=True)
    run_git(root, "mv", f".agent/audit/records/{record_uuid}.json", f".agent/audit/records/archive/{record_uuid}.json")
    commit_all(root, "archive record")
    loaded = load_records(build_inventory(root))
    found = [r for r in loaded.records if r.data and r.data.get("review_uuid") == record_uuid]
    assert len(found) == 1
    assert cell_for(coverage_for(root), "S1.3.5", "A01")["state"] == "current"


def test_record_validation_diagnostics(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"

    record = load_json(root, rel)
    record["bogus"] = 1
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any(d.value == "bogus" for d in diags)

    record = load_json(root, rel)
    del record["bogus"]
    record["verdicts"] = []
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any("Verdicts must cover exactly" in d.action for d in diags)

    record = load_json(root, rel)
    record["verdicts"] = [{"audit": "A01", "verdict": "pass", "notes": ""}]
    record["findings"] = [
        {
            "finding_id": f"{record_uuid}/F01",
            "audit": "A01",
            "status": "resolved",
            "summary": "synthetic",
            "resolution_review_uuid": None,
        }
    ]
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any("resolving record" in d.action for d in diags)


def test_cli_snapshot_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "snapshot", "S1.3.5", "--audit", "A01", "--format", "json"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["unit"] == "S1.3.5"
    assert record["audits"] == ["A01"]
    assert cli_main(["--root", str(root), "snapshot", "S9.9.9", "--audit", "A01"]) == 2
    capsys.readouterr()


@pytest.mark.section_audit_live
class TestRealEvidenceLive:
    def test_real_report_and_snapshot(self) -> None:
        inv = build_inventory(ROOT)
        payload, diags = build_report(inv)
        assert diags == []
        assert payload is not None
        assert payload["coverage"]["counts"]["records"] == 0
        units = payload["coverage"]["units"]
        assert {u["id"] for u in units} == {"S1.3.5", "S3.5.1", "S8.1.1"}
        record = build_snapshot(inv, load_registry(inv), "S1.3.5", ["A01", "A05"])
        files = {f["path"]: f["blob"] for f in record["evidence"]["files"]}
        real_owned = "src/menhir/services/derived_rederive.py"
        assert files[real_owned] == inv.blobs[real_owned]
