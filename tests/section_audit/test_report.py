"""Report rendering and impact contract tests (P2)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from ._factory import (
    AUTHORITY,
    OTHER,
    OWNED,
    build_repo,
    commit_all,
    head_sha,
    load_json,
    make_unit,
    run_git,
    save_json,
    stage,
    write_file,
)
from .test_evidence import add_reachability, coverage_for, unwired_entry
from .test_evidence import write_record as write_evidence_record
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.evidence import build_snapshot, load_records, validate_records
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import load_registry
from scripts.section_audit.report import build_impact, build_report, render_impact_text, render_markdown


def write_record(
    root: Path,
    unit_id: str = "S1.3.5",
    audits: list[str] | None = None,
    findings: list[dict[str, object]] | Callable[[str], list[dict[str, object]]] | None = None,
    verdict: str = "pass",
) -> str:
    inv = build_inventory(root, ref=head_sha(root))
    record = build_snapshot(inv, load_registry(inv), unit_id, audits or ["A01"])
    record["reviewer"] = "Synthetic Reviewer"
    record["reviewed_at"] = "2026-12-11T09:30:00Z"
    record["verdicts"] = [
        {"audit": code, "verdict": verdict, "notes": "synthetic"} for code in record["audits"]
    ]
    if findings is not None:
        record["findings"] = findings(str(record["review_uuid"])) if callable(findings) else findings
    rel = f".agent/audit/records/{record['review_uuid']}.json"
    from ._factory import save_json

    save_json(root, rel, record)
    stage(root, rel)
    commit_all(root, "evidence record")
    return str(record["review_uuid"])


def test_report_deterministic_and_counts(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_record(root)
    first_payload, first_diags = build_report(build_inventory(root))
    second_payload, second_diags = build_report(build_inventory(root))
    assert first_diags == second_diags == []
    assert first_payload is not None and second_payload is not None
    first = render_markdown(first_payload)
    second = render_markdown(second_payload)
    assert first == second
    assert "S1.3.5" in first
    assert first_payload["coverage"]["counts"]["records"] == 1
    assert first_payload["coverage"]["counts"]["current"] >= 1
    owned = {OWNED, AUTHORITY}
    inv = build_inventory(root)
    assert first_payload["owned_paths"] == len(owned)
    assert first_payload["unassigned_paths"] == len(set(inv.source_python()) - owned)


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


def test_report_renders_on_drifted_registry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    rel = "src/menhir/services/drifted.py"
    write_file(root, rel, "VALUE = 1\n")
    stage(root, rel)
    commit_all(root, "add unbaselined source file")
    assert cli_main(["--root", str(root), "report", "--format", "markdown"]) == 1
    out = capsys.readouterr().out
    assert "## Registry diagnostics" in out
    assert rel in out
    assert "## S1.3.5" in out
    assert cli_main(["--root", str(root), "report", "--format", "json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["registry_diagnostics"]
    assert payload["coverage"]["units"]


def test_findings_grouped_by_unit_and_audit(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    finding_uuid_holder: dict[str, str] = {}

    def make_findings(uuid_value: str) -> list[dict[str, object]]:
        finding_uuid_holder["uuid"] = uuid_value
        return [
            {
                "finding_id": f"{uuid_value}/F01",
                "audit": "A01",
                "status": "open",
                "summary": "synthetic grouped defect",
                "resolution_review_uuid": None,
            }
        ]

    write_record(root, findings=make_findings, verdict="fail")
    finding_uuid = finding_uuid_holder["uuid"]
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    markdown = render_markdown(payload)
    assert "### S1.3.5 / A01" in markdown
    assert f"{finding_uuid}/F01" in markdown


def test_impact_includes_tests_and_entrypoint_registration(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_file(root, "tests/test_owned.py", "def test_owned() -> None:\n    assert False\n")
    write_file(root, OWNED, '"""Owned v2."""\n\ndef run_owned() -> int:\n    return 3\n')
    stage(root, "tests/test_owned.py", OWNED)
    commit_all(root, "change owned and its test")
    impact = build_impact(root, base, head_sha(root))
    assert "S1.3.5" in {u["id"] for u in impact["affected_units"]}
    assert OWNED in impact["registration_points_changed"]
    assert "tests/test_owned.py" in impact["registration_points_changed"] or "tests/test_owned.py" in {
        p for u in impact["affected_units"] for p in u["changed_paths"]
    }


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


def set_unwired(root: Path, record_uuid: str, unwired_code: list[dict[str, object]]) -> None:
    rel = f".agent/audit/records/{record_uuid}.json"
    record = load_json(root, rel)
    record["unwired_code"] = unwired_code
    save_json(root, rel, record)
    stage(root, rel)
    commit_all(root, "update unwired code")


def test_unwired_entries_shown_in_coverage_and_markdown(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    record_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(root, record_uuid, [unwired_entry()])
    coverage = coverage_for(root)
    expected = [
        {
            "unit": "S1.3.5",
            "review_uuid": record_uuid,
            "state": "current",
            "symbol": f"{OWNED}#run_owned",
            "reachability": "UNWIRED",
            "evidence": "grep found no caller",
            "disposition": "undecided",
            "reason": "needs owner decision",
        }
    ]
    assert coverage["unwired_code"] == {"units_recorded": 1, "units_total": 2, "entries": expected}
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    assert payload["coverage"]["unwired_code"] == coverage["unwired_code"]
    markdown = render_markdown(payload)
    assert "## Unwired code" in markdown
    assert "Recorded for 1 of 2 units." in markdown
    assert "| Unit | Symbol | Reachability | Disposition | Reason | A01 state |" in markdown
    assert (
        f"| S1.3.5 | {OWNED}#run_owned | UNWIRED | undecided | needs owner decision | current |"
        in markdown.splitlines()
    )


def test_unit_with_a01_record_but_no_unwired_field_is_not_recorded(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_evidence_record(root, "S1.3.5", ["A01"])
    coverage = coverage_for(root)
    assert coverage["unwired_code"] == {"units_recorded": 0, "units_total": 2, "entries": []}
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    markdown = render_markdown(payload)
    assert "Recorded for 0 of 2 units." in markdown
    assert "| Unit | Symbol |" not in markdown


def test_empty_unwired_list_is_recorded_without_table(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    record_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(root, record_uuid, [])
    coverage = coverage_for(root)
    assert coverage["unwired_code"] == {"units_recorded": 1, "units_total": 2, "entries": []}
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    markdown = render_markdown(payload)
    assert "Recorded for 1 of 2 units." in markdown
    assert "| Unit | Symbol |" not in markdown


def test_superseded_unwired_entries_disappear(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    old_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(root, old_uuid, [unwired_entry(symbol=f"{OWNED}#Worker.run")])
    new_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"], supersedes=old_uuid)
    set_unwired(root, new_uuid, [unwired_entry(symbol=f"{OWNED}#Worker")])
    coverage = coverage_for(root)
    entries = coverage["unwired_code"]["entries"]
    assert [entry["symbol"] for entry in entries] == [f"{OWNED}#Worker"]
    assert {entry["review_uuid"] for entry in entries} == {new_uuid}
    assert coverage["unwired_code"]["units_recorded"] == 1


def test_stale_a01_cell_state_shows_on_unwired_entry(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    record_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(root, record_uuid, [unwired_entry()])
    write_file(
        root,
        OWNED,
        '"""Owned changed."""\n\n\ndef run_owned() -> int:\n    return 5\n\n\nclass Worker:\n    def run(self) -> int:\n        return 2\n',
    )
    commit_all(root, "change owned after record")
    coverage = coverage_for(root)
    entries = coverage["unwired_code"]["entries"]
    assert [entry["state"] for entry in entries] == ["stale"]
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    markdown = render_markdown(payload)
    assert (
        f"| S1.3.5 | {OWNED}#run_owned | UNWIRED | undecided | needs owner decision | stale |"
        in markdown.splitlines()
    )


def test_unwired_reason_pipe_and_newline_escaped_on_one_row(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    record_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(root, record_uuid, [unwired_entry(reason="needs | owner\nsplit decision")])
    payload, diags = build_report(build_inventory(root))
    assert diags == []
    assert payload is not None
    markdown = render_markdown(payload)
    row = f"| S1.3.5 | {OWNED}#run_owned | UNWIRED | undecided | needs \\| owner split decision | current |"
    assert row in markdown.splitlines()
    assert "needs | owner\nsplit" not in markdown


def test_unwired_entries_sorted_by_unit_then_symbol(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_reachability(root, "UNWIRED")
    unit_rel = ".agent/audit/units/S3.5.1.json"
    unit = load_json(root, unit_rel)
    unit["audits"] = sorted(set(unit["audits"]) | {"A01"})
    unit["exclusions"] = [excl for excl in unit["exclusions"] if excl.get("audit") != "A01"]
    save_json(root, unit_rel, unit)
    commit_all(root, "assign A01 to S3.5.1")
    first_uuid, _ = write_evidence_record(root, "S1.3.5", ["A01"])
    set_unwired(
        root,
        first_uuid,
        [unwired_entry(symbol=f"{OWNED}#Worker.run"), unwired_entry(symbol=f"{OWNED}#Worker")],
    )
    second_uuid, _ = write_evidence_record(root, "S3.5.1", ["A01"])
    set_unwired(root, second_uuid, [unwired_entry(symbol=f"{AUTHORITY}#decide")])
    coverage = coverage_for(root)
    entries = coverage["unwired_code"]["entries"]
    assert [(entry["unit"], entry["symbol"]) for entry in entries] == [
        ("S1.3.5", f"{OWNED}#Worker"),
        ("S1.3.5", f"{OWNED}#Worker.run"),
        ("S3.5.1", f"{AUTHORITY}#decide"),
    ]


def _targeted_json(
    root: Path, capsys: pytest.CaptureFixture[str], *selectors: str
) -> tuple[int, dict[str, object]]:
    code = cli_main(["--root", str(root), "report", "--format", "json", *selectors])
    return code, json.loads(capsys.readouterr().out)


def _finding(uuid_value: str, status: str, resolution: str | None) -> dict[str, object]:
    return {
        "finding_id": f"{uuid_value}/F01",
        "audit": "A01",
        "status": status,
        "summary": "synthetic targeted defect",
        "resolution_review_uuid": resolution,
    }


def test_targeted_entries_equal_full_report_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = build_repo(tmp_path)
    holder: dict[str, str] = {}

    def open_finding(uuid_value: str) -> list[dict[str, object]]:
        holder["origin"] = uuid_value
        return [_finding(uuid_value, "open", None)]

    write_record(root, "S1.3.5", ["A01"], findings=open_finding, verdict="fail")
    origin = holder["origin"]
    write_record(root, "S3.5.1", ["A02"])
    # A record of another unit resolves the finding.
    write_record(root, "S3.5.1", ["A11"], findings=lambda u: [_finding(origin, "resolved", u)])
    full_code, full = _targeted_json(root, capsys)
    assert full_code == 0 and "scope" not in full
    full_cov = full["coverage"]
    assert isinstance(full_cov, dict)
    code, targeted = _targeted_json(root, capsys, "--unit", "S1.3.5")
    assert code == 0
    assert targeted["scope"] == ["S1.3.5"]
    cov = targeted["coverage"]
    assert isinstance(cov, dict)
    assert cov["units"] == [u for u in full_cov["units"] if u["id"] == "S1.3.5"]
    assert cov["findings"] == [f for f in full_cov["findings"] if f["unit"] == "S1.3.5"]
    assert cov["findings"][0]["status"] == "resolved"
    assert cov["end_to_end_paths"] == []
    assert cov["records"] == [r for r in full_cov["records"] if r["unit"] == "S1.3.5"]
    assert cov["counts"]["records"] == 1
    assert cov["counts"]["resolved_findings"] == 1
    assert cov["unwired_code"]["units_total"] == 1
    _, other = _targeted_json(root, capsys, "--unit", "S3.5.1")
    other_cov = other["coverage"]
    assert isinstance(other_cov, dict)
    assert other_cov["findings"] == []  # it resolved the finding but does not own it
    assert {r["unit"] for r in other_cov["records"]} == {"S3.5.1"}


def test_targeted_report_sees_caller_outside_the_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = build_repo(tmp_path)
    write_record(root, "S1.3.5", ["A01"])
    write_file(
        root,
        "src/menhir/services/newcaller.py",
        "from menhir.services.owned import run_owned\n\n\ndef again() -> int:\n    return run_owned()\n",
    )
    commit_all(root, "new caller")
    _, targeted = _targeted_json(root, capsys, "--unit", "S1.3.5")
    cov = targeted["coverage"]
    assert isinstance(cov, dict)
    cell = cov["units"][0]["cells"][0]
    assert cell["state"] == "stale"
    assert any("new caller: src/menhir/services/newcaller.py" in r for r in cell["reasons"])


def test_malformed_record_of_unselected_unit_blocks_targeted_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = build_repo(tmp_path)
    bad = write_record(root, "S3.5.1", ["A02"])
    rel = f".agent/audit/records/{bad}.json"
    record = load_json(root, rel)
    record["bogus"] = True
    save_json(root, rel, record)
    stage(root, rel)
    code = cli_main(["--root", str(root), "report", "--format", "json", "--unit", "S1.3.5"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert any(d["value"] == "bogus" for d in payload["diagnostics"])


def test_targeted_unknown_selectors_exit_2_and_section_is_exact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "report", "--unit", "S9.9.9"]) == 2
    assert "unknown unit" in capsys.readouterr().err
    assert cli_main(["--root", str(root), "report", "--section", "S7"]) == 2
    assert "error:" in capsys.readouterr().err
    write_file(root, ".agent/work-sections.md", (root / ".agent/work-sections.md").read_text(encoding="utf-8") + "\n### S10.1 Tenth (synthetic)\n")
    save_json(root, ".agent/audit/units/S10.1.1.json", make_unit("S10.1.1", "S10.1", owns=[], audits=["A01"]))
    commit_all(root, "add S10 unit")
    _, only_s1 = _targeted_json(root, capsys, "--section", "S1")
    assert only_s1["scope"] == ["S1.3.5"]
    _, union = _targeted_json(root, capsys, "--section", "S1", "--unit", "S10.1.1", "--section", "S3")
    assert union["scope"] == ["S1.3.5", "S10.1.1", "S3.5.1"]
    markdown_code = cli_main(["--root", str(root), "report", "--section", "S3"])
    markdown = capsys.readouterr().out
    assert markdown_code in (0, 1)
    assert "Targeted report covering S3.5.1 only" in markdown
    assert "Not included in a targeted report." in markdown
