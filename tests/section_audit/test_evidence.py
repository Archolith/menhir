"""Evidence record, snapshot and staleness tests over synthetic histories (P2)."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ._factory import AUTHORITY, OTHER, OWNED, ROOT, build_repo, commit_all, head_sha, load_json, run_git, save_json, stage, write_file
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


def coverage_raw(root: Path) -> dict[str, Any]:
    """Coverage without the validation-clean assertion (for invalid-record cases)."""
    inv = build_inventory(root)
    return compute_coverage(inv, load_registry(inv), load_records(inv))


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


def test_caller_owned_by_another_unit_is_compared_like_any_other(tmp_path: Path) -> None:
    """S3.5.1 owns a file importing S1.3.5's: recorded, it stays current; added later, it is new."""
    root = build_repo(tmp_path)
    before = head_sha(root)
    write_record(root, "S1.3.5", ["A01"])
    source = (root / AUTHORITY).read_text(encoding="utf-8")
    write_file(root, AUTHORITY, source + "\n\nfrom menhir.services.owned import run_owned  # noqa\n")
    stage(root, AUTHORITY)
    commit_all(root, "another unit's file calls the owned module")

    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "stale" and f"new caller: {AUTHORITY}" in cell["reasons"]
    impact = build_impact(root, before, head_sha(root))
    assert {"unit": "S1.3.5", "owned_path": OWNED, "caller": AUTHORITY} in impact["new_callers"]

    root = build_repo(tmp_path / "recorded")
    write_file(root, AUTHORITY, source + "\n\nfrom menhir.services.owned import run_owned  # noqa\n")
    stage(root, AUTHORITY)
    commit_all(root, "the caller exists before the review")
    _, record = write_record(root, "S1.3.5", ["A01"])
    assert AUTHORITY in record["evidence"]["observed_callers"]
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert (cell["state"], cell["reasons"]) == ("current", [])


def test_files_of_one_unit_are_not_its_own_callers(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    rel = ".agent/audit/units/S1.3.5.json"
    unit = load_json(root, rel)
    unit["owns"] = sorted([OWNED, OTHER])
    unit["watches"] = []
    save_json(root, rel, unit)
    stage(root, rel)
    commit_all(root, "one unit owns both the module and its caller")
    inv = build_inventory(root, ref=head_sha(root))
    record = build_snapshot(inv, load_registry(inv), "S1.3.5", ["A01"])
    assert record["evidence"]["observed_callers"] == []
    impact = build_impact(root, f"{head_sha(root)}~1", head_sha(root))
    assert [c for c in impact["new_callers"] if c["unit"] == "S1.3.5"] == []


def test_missing_reviewed_commit_is_unknown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"
    record = load_json(root, rel)
    record["reviewed_commit"] = "f" * 40
    save_json(root, rel, record)
    stage(root, rel)
    cell = cell_for(coverage_raw(root), "S1.3.5", "A01")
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


def test_blocked_verdict_superseding_pass_is_unknown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    first_uuid, _ = write_record(root, "S1.3.5", ["A01"], verdict="pass")
    write_record(root, "S1.3.5", ["A01"], verdict="blocked", prior=first_uuid, supersedes=first_uuid)
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "unknown"
    assert any("verdict blocked" in r for r in cell["reasons"])


def test_template_only_reviewer_set_is_not_current(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    head = head_sha(root)
    inv = build_inventory(root, ref=head)
    record = build_snapshot(inv, load_registry(inv), "S1.3.5", ["A01"])
    record["reviewer"] = REVIEWER
    rel = f".agent/audit/records/{record['review_uuid']}.json"
    save_json(root, rel, record)
    stage(root, rel)
    commit_all(root, "file template with only reviewer set")
    cell = cell_for(coverage_raw(root), "S1.3.5", "A01")
    assert cell["state"] == "unknown"
    assert any("verdict not_run" in r for r in cell["reasons"])


def test_partial_rerun_two_audit_unit(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    first_uuid, _ = write_record(root, "S3.5.1", ["A02", "A11"])
    write_file(root, AUTHORITY, '"""Authority v2."""\n\ndef decide() -> bool:\n    return False\n')
    stage(root, AUTHORITY)
    commit_all(root, "change authority")
    coverage = coverage_for(root)
    assert cell_for(coverage, "S3.5.1", "A02")["state"] == "stale"
    assert cell_for(coverage, "S3.5.1", "A11")["state"] == "stale"
    write_record(root, "S3.5.1", ["A02"], prior=first_uuid, supersedes=first_uuid)
    coverage = coverage_for(root)
    assert cell_for(coverage, "S3.5.1", "A02")["state"] == "current"
    assert cell_for(coverage, "S3.5.1", "A11")["state"] == "stale"


def add_x_codes(root: Path, codes: tuple[str, ...] = ("X01",)) -> None:
    taxonomy = load_json(root, ".agent/audit/taxonomy.json")
    taxonomy["audits"].extend({"code": code, "name": f"Synthetic {code}"} for code in codes)
    save_json(root, ".agent/audit/taxonomy.json", taxonomy)
    for unit_id in ("S1.3.5", "S3.5.1"):
        rel = f".agent/audit/units/{unit_id}.json"
        unit = load_json(root, rel)
        unit["audits"].extend(codes)
        save_json(root, rel, unit)
    commit_all(root, "add X codes")


def test_record_before_x_codes_reads_never_reviewed(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    add_x_codes(root)
    coverage = coverage_for(root)
    assert cell_for(coverage, "S1.3.5", "X01")["state"] == "never_reviewed"
    assert cell_for(coverage, "S3.5.1", "X01")["state"] == "never_reviewed"
    assert cell_for(coverage, "S1.3.5", "A01")["state"] != "current"


def test_snapshot_emits_not_run_row_per_x_code(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_x_codes(root, ("X01", "X02"))
    inv = build_inventory(root)
    record = build_snapshot(inv, load_registry(inv), "S1.3.5", ["A01", "X01", "X02"])
    assert record["verdicts"] == [
        {"audit": code, "verdict": "not_run", "notes": ""} for code in ("A01", "X01", "X02")
    ]


def test_incomplete_evidence_files(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"
    record = load_json(root, rel)
    record["evidence"]["files"] = []
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any(d.value == OWNED for d in diags)
    commit_all(root, "gut evidence files")
    write_file(root, OWNED, '"""Owned v2."""\n\ndef run_owned() -> int:\n    return 3\n')
    stage(root, OWNED)
    commit_all(root, "change owned after incomplete record")
    assert cell_for(coverage_raw(root), "S1.3.5", "A01")["state"] != "current"


def test_unstaged_owned_edit_not_current(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    assert cell_for(coverage_for(root), "S1.3.5", "A01")["state"] == "current"
    write_file(root, OWNED, '"""Unstaged edit."""\n\ndef run_owned() -> int:\n    return 99\n')
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "stale"
    assert any("working tree" in r for r in cell["reasons"])


def test_shallow_clone_is_unknown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{root.as_posix()}", str(clone)],
        check=True,
        capture_output=True,
        text=True,
    )
    inv = build_inventory(clone)
    cov = compute_coverage(inv, load_registry(inv), load_records(inv))
    cell = cell_for(cov, "S1.3.5", "A01")
    assert cell["state"] == "unknown"
    assert any("shallow" in r for r in cell["reasons"])


def test_method_taxonomy_and_unit_digest_staleness(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, original = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"
    original_taxonomy_digest = original["evidence"]["taxonomy_digest"]
    original_unit_digest = original["evidence"]["unit_definition_digest"]

    def mutate(**evidence_changes: Any) -> dict[str, Any]:
        record = load_json(root, rel)
        record["method_version"] = 1
        record["evidence"]["taxonomy_digest"] = original_taxonomy_digest
        record["evidence"]["unit_definition_digest"] = original_unit_digest
        for key, value in evidence_changes.items():
            if key == "method_version":
                record["method_version"] = value
            else:
                record["evidence"][key] = value
        save_json(root, rel, record)
        stage(root, rel)
        return cell_for(coverage_raw(root), "S1.3.5", "A01")

    assert any("method version" in r for r in mutate(method_version=2)["reasons"])
    assert any("taxonomy digest" in r for r in mutate(taxonomy_digest="0" * 64)["reasons"])
    assert any("unit definition" in r for r in mutate(unit_definition_digest="0" * 64)["reasons"])


def test_test_file_change_stales_coverage(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    write_file(root, "tests/test_owned.py", "def test_owned() -> None:\n    assert False\n")
    stage(root, "tests/test_owned.py")
    commit_all(root, "change owned test file")
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "stale"
    assert any("tests/test_owned.py" in r for r in cell["reasons"])


def test_historical_deletion_stales_coverage(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    run_git(root, "rm", "-q", OTHER)
    commit_all(root, "delete watched file")
    cell = cell_for(coverage_for(root), "S1.3.5", "A01")
    assert cell["state"] == "stale"
    assert any(OTHER in r for r in cell["reasons"])


def test_self_invalidating_evidence_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "snapshot", "S1.3.5", "--audit", "A01", "--evidence", "CHANGELOG.md"]) == 2
    assert "self-invalidating" in capsys.readouterr().err
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"
    record = load_json(root, rel)
    record["evidence"]["files"].append({"path": "CHANGELOG.md", "blob": "f" * 40})
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any(d.value == "CHANGELOG.md" and "self-invalidating" in d.action for d in diags)


def test_record_hygiene_diagnostics(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    rel = f".agent/audit/records/{record_uuid}.json"

    record = load_json(root, rel)
    record["evidence"]["files"][0]["bogus"] = 1
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any(d.value == "bogus" for d in diags)

    record = load_json(root, rel)
    del record["evidence"]["files"][0]["bogus"]
    record["exclusions"] = "A01"
    record["findings"] = "broken"
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any(d.value == "exclusions" for d in diags)
    assert any(d.value == "findings" for d in diags)

    record = load_json(root, rel)
    record["exclusions"] = [
        {"audit": code, "reason": "Not in synthetic pilot scope."} for code in ("A02", "A11")
    ]
    record["findings"] = [
        {
            "finding_id": f"{record_uuid}/F01",
            "audit": "A01",
            "status": "resolved",
            "summary": "synthetic",
            "resolution_review_uuid": str(uuid.uuid4()),
        }
    ]
    save_json(root, rel, record)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any("resolving record" in d.action for d in diags)

    write_record(root, "S3.5.1", ["A02"], supersedes=record_uuid)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any("share the same unit" in d.action for d in diags)


@pytest.mark.section_audit_live
class TestRealEvidenceLive:
    def test_real_report_and_snapshot(self) -> None:
        inv = build_inventory(ROOT)
        payload, diags = build_report(inv)
        assert diags == []
        assert payload is not None
        filed = list((ROOT / ".agent" / "audit" / "records").glob("*.json"))
        assert payload["coverage"]["counts"]["records"] == len(filed)
        units = payload["coverage"]["units"]
        assert {u["id"] for u in units} == {"S1.1.3", "S1.1.7", "S1.1.8", "S1.1.9", "S1.1.10", "S1.2.3", "S1.2.5", "S1.2.6", "S1.2.7", "S1.2.8", "S1.2.9", "S1.2.10", "S1.3.6", "S1.3.7", "S1.3.8", "S1.3.9", "S1.3.11", "S1.3.12", "S1.4.1", "S1.4.2", "S1.5.1", "S1.5.2", "S1.5.3", "S1.5.4", "S1.5.5", "S1.5.6", "S1.5.7", "S1.6.1", "S1.6.2", "S1.6.3", "S1.6.4", "S1.6.5", "S1.6.6", "S1.6.7", "S1.6.8", "S1.7.1", "S1.7.2", "S1.7.3", "S1.7.4", "S1.8.1", "S1.8.2", "S1.8.3", "S1.8.4", "S1.8.5", "S1.8.6", "S1.9.1", "S1.9.2", "S1.9.3", "S1.9.4", "S1.9.5", "S2.1.1", "S2.1.2", "S2.1.3", "S2.1.4", "S2.1.5", "S2.1.6", "S2.1.7", "S2.2.1", "S2.2.2", "S2.2.3", "S2.2.4", "S2.2.5", "S2.2.6", "S2.2.7", "S2.2.8", "S2.2.9", "S2.2.10", "S2.3.1", "S2.3.2", "S2.3.3", "S2.3.4", "S2.3.5", "S2.3.6", "S3.1.1", "S3.1.2", "S3.1.4", "S3.1.5", "S3.2.1", "S3.2.2", "S3.2.3", "S3.2.4", "S3.3.1", "S3.3.2", "S3.3.3", "S3.3.4", "S3.3.5", "S3.3.6", "S3.3.7", "S3.4.1", "S3.4.2", "S3.4.3", "S3.5.2", "S3.5.3", "S3.5.4", "S3.5.5", "S3.5.6", "S3.5.7", "S3.5.8", "S3.5.9", "S3.5.10", "S3.6.1", "S3.6.2", "S3.6.3", "S4.1.1", "S4.1.2", "S4.1.3", "S4.1.4", "S4.1.5", "S4.1.6", "S4.1.7", "S4.2.1", "S4.2.2", "S4.2.3", "S4.2.4", "S4.2.5", "S4.2.6", "S4.3.1", "S4.3.2", "S4.3.3", "S4.3.4", "S4.3.5", "S4.3.6", "S4.3.7", "S5.1.1", "S5.1.2", "S5.1.3", "S5.1.4", "S5.1.5", "S5.2.1", "S5.2.2", "S5.2.3", "S5.3.1", "S5.3.2", "S5.3.3", "S5.3.4", "S6.1.1", "S6.1.10", "S6.1.2", "S6.1.3", "S6.1.4", "S6.1.5", "S6.1.6", "S6.1.7", "S6.1.8", "S6.1.9", "S6.2.1", "S6.2.2", "S6.2.3", "S6.2.4", "S6.2.5", "S6.3.1", "S6.3.10", "S6.3.2", "S6.3.3", "S6.3.4", "S6.3.5", "S6.3.9", "S6.4.1", "S6.4.2", "S6.4.3", "S6.4.4", "S6.4.5", "S6.4.6", "S6.4.7", "S6.4.8", "S7.1.1", "S7.1.2", "S7.1.3", "S7.1.4", "S7.1.5", "S7.1.6", "S7.1.7", "S7.1.8", "S7.2.1", "S7.2.2", "S7.2.3", "S7.2.4", "S7.2.5", "S7.2.6", "S7.2.7", "S7.2.8", "S7.2.9", "S7.3.1", "S7.3.2", "S7.3.3", "S7.3.4", "S7.3.5", "S7.3.6", "S3.5.11", "S6.1.11", "S7.1.9", "S7.1.10", "S7.1.11", "S3.5.12", "S3.6.4", "S4.1.8", "S4.4.1", "S4.4.2", "S4.4.3", "S4.4.4", "S3.1.6", "S6.3.11"}
        record = build_snapshot(inv, load_registry(inv), "S1.9.5", ["A01", "A05"])
        files = {f["path"]: f["blob"] for f in record["evidence"]["files"]}
        real_owned = "src/menhir/services/derived_rederive.py"
        assert files[real_owned] == inv.blobs[real_owned]


def test_scoped_extra_files_and_finding_freshness(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    path = "tests/test_extra.py"
    write_file(root, path, "# extra\n")
    commit_all(root, "add extra test")
    args = ["--root", str(root), "--ref", "HEAD", "snapshot", "S3.5.1", "--audit", "A02,A11"]
    assert cli_main([*args, "--evidence-for", f"A11={path}"]) == 0
    record = json.loads(capsys.readouterr().out)
    uuid = record["review_uuid"]
    record["reviewer"] = REVIEWER
    record["verdicts"] = [
        {"audit": code, "verdict": "fail" if code == "A02" else "pass", "notes": "checked"}
        for code in record["audits"]
    ]
    record["findings"] = [{
        "finding_id": f"{uuid}/F01", "audit": "A02", "status": "open",
        "summary": "synthetic defect", "resolution_review_uuid": None,
    }]
    rel = f".agent/audit/records/{uuid}.json"
    save_json(root, rel, record)
    commit_all(root, "file scoped review")
    write_file(root, path, "# changed\n")
    cov = coverage_for(root)
    assert cell_for(cov, "S3.5.1", "A02")["state"] == "current"
    assert cov["findings"][0]["origin_state"] == "current"
    assert cell_for(cov, "S3.5.1", "A11")["state"] == "stale"
    stage(root, path)
    write_file(root, AUTHORITY, "# changed shared code\n")
    cov = coverage_for(root)
    assert cell_for(cov, "S3.5.1", "A02")["state"] == "stale"
    assert cov["findings"][0]["origin_state"] == "stale"
    extra = next(item for item in record["evidence"]["files"] if item["path"] == path)
    extra["blob"] = "0" * 40
    save_json(root, rel, record)
    assert cell_for(coverage_raw(root), "S3.5.1", "A02")["state"] == "unknown"


def test_scope_cannot_hide_required_files_or_use_unknown_codes(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    args = ["--root", str(root), "snapshot", "S1.3.5", "--audit", "A01"]
    for spec in (f"A01={OWNED}", "A01=tests/test_owned.py", f"A11={AUTHORITY}", f"={AUTHORITY}", f"A01,A01={AUTHORITY}"):
        assert cli_main([*args, "--evidence-for", spec]) == 2
    assert cli_main([*args, "--evidence", AUTHORITY, "--evidence-for", f"A01={AUTHORITY}"]) == 2
    uuid, record = write_record(root, "S1.3.5", ["A01"])
    item = next(f for f in record["evidence"]["files"] if f["path"] == OWNED)
    item["audits"] = ["A01"]
    save_json(root, f".agent/audit/records/{uuid}.json", record)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    assert any("must stay shared" in d.action for d in diags)
    assert cell_for(coverage_raw(root), "S1.3.5", "A01")["state"] == "unknown"


TAXONOMY_REL = ".agent/audit/taxonomy.json"


def add_reachability(root: Path, *values: str) -> None:
    """Extend the taxonomy reachability values before filing a record."""
    taxonomy = load_json(root, TAXONOMY_REL)
    taxonomy["reachability"] = sorted(set(taxonomy["reachability"]) | set(values))
    save_json(root, TAXONOMY_REL, taxonomy)
    commit_all(root, "extend reachability taxonomy")


def unwired_entry(**changes: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "symbol": f"{OWNED}#run_owned",
        "reachability": "UNWIRED",
        "evidence": "grep found no caller",
        "disposition": "undecided",
        "reason": "needs owner decision",
    }
    entry.update(changes)
    return entry


def unwired_diags(root: Path, record: dict[str, Any], **changes: Any) -> list[str]:
    """Validate one record after applying field changes; returns 'value: action' texts."""
    updated = dict(record)
    updated.update(changes)
    rel = f".agent/audit/records/{updated['review_uuid']}.json"
    save_json(root, rel, updated)
    stage(root, rel)
    inv = build_inventory(root)
    diags = validate_records(inv, load_registry(inv), load_records(inv))
    return [f"{d.value}: {d.action}" for d in diags]


def test_unwired_absent_and_empty_list_validate_clean(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED", "TEST_ONLY")
    _, record = write_record(root, "S1.3.5", ["A01"])
    assert unwired_diags(root, record) == []
    assert unwired_diags(root, record, unwired_code=[]) == []


def test_unwired_valid_entries_validate_clean(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED", "TEST_ONLY")
    _, record = write_record(root, "S1.3.5", ["A01"])
    assert unwired_diags(root, record, unwired_code=[unwired_entry()]) == []

    method = unwired_entry(symbol=f"{OWNED}#Worker.run", disposition="keep")
    test_only = unwired_entry(
        symbol=f"{OWNED}#Worker", reachability="TEST_ONLY", reason="only the test suite calls it"
    )
    assert unwired_diags(root, record, unwired_code=[method, test_only]) == []


def test_unwired_shape_diagnostics(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])

    diags = unwired_diags(root, record, unwired_code=f"{OWNED}#run_owned")
    assert any("unwired_code must be a list of unwired-code entries" in d for d in diags)

    diags = unwired_diags(root, record, unwired_code=[f"{OWNED}#run_owned"])
    assert any("Each unwired_code entry must be an object" in d for d in diags)

    missing = unwired_entry()
    del missing["reason"]
    diags = unwired_diags(root, record, unwired_code=[missing])
    assert any(d.startswith("reason: Add the required unwired_code field") for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(note="extra")])
    assert any(d.startswith("note: Remove unexpected unwired_code field") for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol=OWNED)])
    assert any("exactly one '#'" in d for d in diags)


def test_unwired_symbol_path_diagnostics(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol="tests/test_owned.py#test_owned")])
    assert any("path must be under src/" in d for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol="src/menhir/data.txt#thing")])
    assert any("path must end with .py" in d for d in diags)

    # OTHER is watched by S1.3.5 and therefore already in this record's evidence.files.
    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol=f"{AUTHORITY}#decide")])
    assert any("must be one of this record's evidence.files paths" in d for d in diags)


def test_unwired_symbol_must_exist_at_reviewed_blob(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol=f"{OWNED}#ghost")])
    assert any("not found" in d and "#ghost" in d for d in diags)

    unreadable = dict(record)
    unreadable["evidence"] = dict(record["evidence"])
    unreadable["evidence"]["files"] = [
        {**item, "blob": "1" * 40} if item["path"] == OWNED else item
        for item in record["evidence"]["files"]
    ]
    diags = unwired_diags(root, unreadable, unwired_code=[unwired_entry()])
    assert not any("not found" in d for d in diags)


def test_unwired_symbol_deleted_after_review_stays_valid(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])
    assert unwired_diags(root, record, unwired_code=[unwired_entry()]) == []
    write_file(
        root,
        OWNED,
        '"""Owned module after run_owned was removed."""\n\n\n'
        "class Worker:\n    def run(self) -> int:\n        return 2\n",
    )
    stage(root, OWNED)
    commit_all(root, "remove run_owned after the review")
    diags = unwired_diags(root, record, unwired_code=[unwired_entry()])
    assert not any("run_owned" in d for d in diags)


def test_unwired_reachability_disposition_and_duplicate_diagnostics(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED", "TEST_ONLY")
    _, record = write_record(root, "S1.3.5", ["A01"])

    for wired in ("LIVE", "OPT_IN", "CONDITIONAL"):
        diags = unwired_diags(root, record, unwired_code=[unwired_entry(reachability=wired)])
        assert any(d.startswith(f"{wired}: ") and "wired value" in d for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(reachability="SOMETIMES")])
    assert any(d.startswith("SOMETIMES: ") and "defined in taxonomy.json" in d for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(evidence="  ")])
    assert any(d.startswith("evidence: Give every unwired_code entry a nonempty evidence") for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(reason="")])
    assert any(d.startswith("reason: Give every unwired_code entry a nonempty reason") for d in diags)

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(disposition="delete")])
    assert any(d.startswith("delete: disposition must be one of") for d in diags)

    unknown_removal = unwired_entry(reachability="UNKNOWN", disposition="remove")
    diags = unwired_diags(root, record, unwired_code=[unknown_removal])
    assert any("never justifies removal" in d for d in diags)
    assert unwired_diags(root, record, unwired_code=[unwired_entry(disposition="remove")]) == []

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(), unwired_entry()])
    assert any("Remove the duplicate unwired_code symbol" in d for d in diags)


def test_unwired_requires_a01_in_record_audits(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S3.5.1", ["A02"])
    entry = unwired_entry(symbol=f"{AUTHORITY}#decide")
    diags = unwired_diags(root, record, unwired_code=[entry])
    assert any("requires audit A01 in the record's audits" in d for d in diags)


def test_unwired_is_rejected_on_an_end_to_end_record(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])
    end_to_end = {**record, "unit": None, "end_to_end_path": "E01"}
    assert not any("unwired_code" in d for d in unwired_diags(root, end_to_end))
    for value in ([], [unwired_entry()]):
        diags = unwired_diags(root, end_to_end, unwired_code=value)
        assert any("belongs on a unit record" in d for d in diags)


def test_unwired_symbol_rejects_a_trailing_newline(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])
    diags = unwired_diags(root, record, unwired_code=[unwired_entry(symbol=f"{OWNED}#run_owned\n")])
    assert any("exactly one '#'" in d for d in diags)


def test_unwired_supersede_requires_the_field_when_target_has_it(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    old_uuid, old = write_record(root, "S1.3.5", ["A01"])
    assert unwired_diags(root, old, unwired_code=[unwired_entry()]) == []
    _, new = write_record(root, "S1.3.5", ["A01"], supersedes=old_uuid)
    diags = unwired_diags(root, new)
    assert any("Superseding record must carry unwired_code too" in d and old_uuid in d for d in diags)
    assert unwired_diags(root, new, unwired_code=[]) == []


def test_unwired_supersede_has_no_requirement_when_target_lacks_it(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    old_uuid, _ = write_record(root, "S1.3.5", ["A01"])
    _, new = write_record(root, "S1.3.5", ["A01"], supersedes=old_uuid)
    assert unwired_diags(root, new) == []
    assert unwired_diags(root, new, unwired_code=[unwired_entry()]) == []


def test_unwired_free_text_secret_scan(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    _, record = write_record(root, "S1.3.5", ["A01"])

    diags = unwired_diags(root, record, unwired_code=[unwired_entry(reason="api_key=abc123def456")])
    assert any(d.startswith("unwired_code.reason:") for d in diags)

    diags = unwired_diags(
        root, record, unwired_code=[unwired_entry(evidence="reported by owner@example.com")]
    )
    assert any(d.startswith("unwired_code.evidence:") for d in diags)
