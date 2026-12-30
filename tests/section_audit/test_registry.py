"""Registry contract tests over synthetic repos, plus real-registry checks (P1)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ._factory import OTHER, OWNED, build_repo, commit_all, head_sha, load_json, run_git, save_json, stage, write_file
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import (
    Diagnostic,
    baseline_proposal,
    build_scope,
    load_registry,
    validate_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_PARENTS = [
    "S1.1", "S1.2", "S1.3", "S1.4", "S1.5", "S1.6", "S1.7", "S1.8", "S1.9",
    "S2.1", "S2.2", "S2.3", "S3.1", "S3.2", "S3.3",
    "S3.4", "S3.5", "S3.6", "S4.1", "S4.2", "S4.3", "S4.4", "S5.1", "S5.2", "S5.3",
    "S6.1", "S6.2", "S6.3", "S6.4", "S7.1", "S7.2", "S7.3", "S7.4", "S8.1",
    "S8.2", "S8.3",
]


def diags_for(root: Path) -> list[Diagnostic]:
    return validate_registry(build_inventory(root))


def assert_diag(
    diags: list[Diagnostic], *, value: str | None = None, contains: str = "", action_contains: str = ""
) -> Diagnostic:
    for diag in diags:
        if value is not None and diag.value != value:
            continue
        if contains and contains not in diag.value:
            continue
        if action_contains and action_contains not in diag.action:
            continue
        return diag
    raise AssertionError(
        f"no diagnostic value={value!r} contains={contains!r} action={action_contains!r} in:\n"
        + "\n".join(diag.line() for diag in diags)
    )


def mutate_unit(root: Path, unit_id: str, mutate: Callable[[dict[str, Any]], None]) -> None:
    rel = f".agent/audit/units/{unit_id}.json"
    unit = load_json(root, rel)
    mutate(unit)
    save_json(root, rel, unit)
    stage(root, rel)


def test_synthetic_registry_is_valid(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    assert diags_for(root) == []


def test_empty_initializers_are_in_the_denominator(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    baseline = load_json(root, ".agent/audit/baseline.json")
    paths = [entry["path"] for entry in baseline["entries"]]
    assert "src/menhir/__init__.py" in paths
    assert "src/menhir/services/__init__.py" in paths
    assert diags_for(root) == []


def test_duplicate_json_key_rejected(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_file(root, ".agent/audit/taxonomy.json", '{"schema": 1, "schema": 1}\n')
    stage(root, ".agent/audit/taxonomy.json")
    assert_diag(diags_for(root), contains="duplicate key")


def test_duplicate_owners_across_units(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    mutate_unit(root, "S3.5.1", lambda u: u.__setitem__("owns", [*u["owns"], OWNED]) or u.__setitem__("entry_points", [*u["entry_points"], OWNED]))
    assert_diag(diags_for(root), value=OWNED, action_contains="exactly one accountable owner")


def test_case_mismatched_owned_path(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    wrong = "src/menhir/Services/owned.py"
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("owns", [wrong]))
    assert_diag(diags_for(root), value=wrong, action_contains="not a tracked source")


def test_windows_separator_path_rejected(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    bad = "src\\menhir\\services\\owned.py"
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("owns", [bad]))
    diag = assert_diag(diags_for(root), value=bad)
    assert "forward slashes" in diag.action


def test_glob_path_rejected(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    bad = "src/menhir/services/*.py"
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("owns", [bad]))
    diag = assert_diag(diags_for(root), value=bad)
    assert "glob" in diag.action


def test_missing_test_path(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("tests", ["tests/test_missing.py"]))
    assert_diag(diags_for(root), value="tests/test_missing.py", action_contains="not tracked")


def test_invalid_entry_point_symbols(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    entries = [f"{OWNED}#NoSuchThing", f"{OWNED}#Worker.nope", f"{OWNED}#123bad"]
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("entry_points", entries))
    diags = diags_for(root)
    for entry in entries:
        assert_diag(diags, value=entry)


def test_parent_drift_in_unit(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("parent", "S9.9"))
    assert_diag(diags_for(root), value="S9.9", action_contains="ID prefix")


def test_parent_missing_from_work_sections(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    text = (root / ".agent/work-sections.md").read_text(encoding="utf-8")
    write_file(root, ".agent/work-sections.md", text.replace("### S1.3", "### S1.9"))
    stage(root, ".agent/work-sections.md")
    assert_diag(diags_for(root), value="S1.3", action_contains="work-sections")


def test_duplicate_and_unparseable_subsection_headings(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    text = (root / ".agent/work-sections.md").read_text(encoding="utf-8")
    write_file(root, ".agent/work-sections.md", text + "\n### S1.3 Duplicate (synthetic)\n\n### S1..3 Broken (synthetic)\n")
    stage(root, ".agent/work-sections.md")
    diags = diags_for(root)
    assert_diag(diags, value="S1.3", action_contains="duplicate subsection")
    assert_diag(diags, contains="S1..3", action_contains="subsection heading")


def test_stale_baseline_entry(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    baseline = load_json(root, ".agent/audit/baseline.json")
    baseline["entries"].append({"path": "src/menhir/services/ghost.py", "reason": "stale"})
    baseline["entries"].sort(key=lambda e: e["path"])
    save_json(root, ".agent/audit/baseline.json", baseline)
    stage(root, ".agent/audit/baseline.json")
    assert_diag(diags_for(root), value="src/menhir/services/ghost.py", action_contains="stale baseline")


def test_new_tracked_source_missing_from_denominator(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    rel = "src/menhir/services/brand_new.py"
    write_file(root, rel, "VALUE = 1\n")
    stage(root, rel)
    assert_diag(diags_for(root), value=rel, action_contains="Assign this source path")


def test_deleted_source_makes_baseline_stale(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    run_git(root, "rm", "-q", OTHER)
    assert_diag(diags_for(root), value=OTHER, action_contains="stale baseline")


def test_staged_rename_shows_stale_and_missing(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    run_git(root, "mv", OTHER, "src/menhir/services/renamed.py")
    diags = diags_for(root)
    assert_diag(diags, value=OTHER, action_contains="stale baseline")
    assert_diag(diags, value="src/menhir/services/renamed.py", action_contains="Assign this source path")


def test_unknown_schema_version_and_unexpected_field(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    taxonomy = load_json(root, ".agent/audit/taxonomy.json")
    taxonomy["schema"] = 2
    save_json(root, ".agent/audit/taxonomy.json", taxonomy)
    stage(root, ".agent/audit/taxonomy.json")
    assert_diag(diags_for(root), value="2", action_contains="unknown schema")

    root2 = build_repo(tmp_path / "second")
    taxonomy = load_json(root2, ".agent/audit/taxonomy.json")
    taxonomy["bogus"] = True
    save_json(root2, ".agent/audit/taxonomy.json", taxonomy)
    stage(root2, ".agent/audit/taxonomy.json")
    assert_diag(diags_for(root2), value="bogus", action_contains="unexpected field")


def test_audit_coverage_overlap_and_gap(tmp_path: Path) -> None:
    root = build_repo(tmp_path)

    def drop_exclusion(unit: dict[str, Any]) -> None:
        unit["exclusions"] = unit["exclusions"][1:]

    mutate_unit(root, "S1.3.5", drop_exclusion)
    assert_diag(diags_for(root), action_contains="Assign the audit or record an exclusion")

    def overlap(unit: dict[str, Any]) -> None:
        unit["exclusions"] = [*unit["exclusions"], {"audit": "A01", "reason": "overlap"}]

    mutate_unit(root, "S1.3.5", overlap)
    assert_diag(diags_for(root), value="A01", action_contains="both assigned and excluded")


def test_empty_tests_requires_reason_and_a11(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("tests", []))
    diags = diags_for(root)
    assert_diag(diags, value="tests", action_contains="tests_reason")
    assert_diag(diags, value="A11", action_contains="empty tests list requires A11")

    def with_reason(unit: dict[str, Any]) -> None:
        unit["tests_reason"] = "Synthetic gap."

    mutate_unit(root, "S1.3.5", with_reason)
    assert_diag(diags_for(root), value="A11", action_contains="empty tests list requires A11")

    def fixed(unit: dict[str, Any]) -> None:
        unit["audits"] = ["A01", "A11"]
        unit["exclusions"] = [e for e in unit["exclusions"] if e["audit"] != "A11"]

    mutate_unit(root, "S1.3.5", fixed)
    assert diags_for(root) == []


def test_history_reuse_and_successor_cycle(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    save_json(
        root,
        ".agent/audit/history.json",
        {"schema": 1, "retired": [
            {"id": "S1.3.5", "last_parent": "S1.3", "reason": "reuse", "successors": []},
        ]},
    )
    stage(root, ".agent/audit/history.json")
    assert_diag(diags_for(root), value="S1.3.5", action_contains="must not be reused")

    save_json(
        root,
        ".agent/audit/history.json",
        {"schema": 1, "retired": [
            {"id": "S1.3.8", "last_parent": "S1.3", "reason": "a", "successors": ["S1.3.9"]},
            {"id": "S1.3.9", "last_parent": "S1.3", "reason": "b", "successors": ["S1.3.8"]},
        ]},
    )
    stage(root, ".agent/audit/history.json")
    assert_diag(diags_for(root), contains="S1.3.8", action_contains="successor cycle")


def test_symlinked_owned_or_baseline_path_flagged(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    # Record a symlink in the index directly so the test runs on Windows too,
    # where creating a filesystem symlink may not be permitted.
    blob = run_git(root, "hash-object", "-w", "--stdin", input_text=OWNED).strip()
    run_git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},src/menhir/services/linked.py")
    assert build_inventory(root).tracked.get("src/menhir/services/linked.py") == "120000"
    baseline = load_json(root, ".agent/audit/baseline.json")
    baseline["entries"].append({"path": "src/menhir/services/linked.py", "reason": "linked"})
    baseline["entries"].sort(key=lambda e: e["path"])
    save_json(root, ".agent/audit/baseline.json", baseline)
    stage(root, ".agent/audit/baseline.json")
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("watches", [*u["watches"], "src/menhir/services/linked.py"]))
    assert_diag(diags_for(root), value="src/menhir/services/linked.py", action_contains="symlink")


def test_deleted_unstaged_owned_file_is_diagnosed(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    (root / OWNED).unlink()
    assert_diag(diags_for(root), value=OWNED, action_contains="deleted in the working tree")


def test_deleted_unstaged_test_file_is_diagnosed(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    (root / "tests/test_owned.py").unlink()
    assert_diag(diags_for(root), value="tests/test_owned.py", action_contains="deleted in the working tree")


def test_cli_validate_and_scope_at_pinned_ref(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    head = head_sha(root)
    assert cli_main(["--root", str(root), "--ref", head, "validate"]) == 0
    capsys.readouterr()
    assert cli_main(["--root", str(root), "--ref", head, "scope", "S1.3.5", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == "S1.3.5"
    assert payload["callers_to_inspect"] == [OTHER]


def test_validate_accepts_space_and_nonascii_paths(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    rels = ["src/menhir/services/my file.py", "src/menhir/services/café.py"]
    for rel in rels:
        write_file(root, rel, "VALUE = 1\n")
        stage(root, rel)
    baseline = load_json(root, ".agent/audit/baseline.json")
    baseline["entries"].extend({"path": rel, "reason": "synthetic"} for rel in rels)
    baseline["entries"].sort(key=lambda e: e["path"])
    save_json(root, ".agent/audit/baseline.json", baseline)
    stage(root, ".agent/audit/baseline.json")
    assert diags_for(root) == []


def test_validate_never_rewrites_baseline(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    before = (root / ".agent/audit/baseline.json").read_bytes()
    assert cli_main(["--root", str(root), "validate"]) == 0
    assert (root / ".agent/audit/baseline.json").read_bytes() == before


def test_baseline_proposal_emits_without_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    rel = "src/menhir/services/brand_new.py"
    write_file(root, rel, "VALUE = 1\n")
    stage(root, rel)
    commit_all(root, "add brand new")
    baseline = load_json(root, ".agent/audit/baseline.json")
    baseline["entries"].append({"path": "src/menhir/services/ghost.py", "reason": "stale"})
    baseline["entries"].append({"path": OWNED, "reason": "now owned"})
    baseline["entries"].sort(key=lambda e: e["path"])
    save_json(root, ".agent/audit/baseline.json", baseline)
    stage(root, ".agent/audit/baseline.json")
    before = (root / ".agent/audit/baseline.json").read_bytes()

    payload = baseline_proposal(build_inventory(root))
    assert payload["add"] == [rel]
    assert payload["remove_stale"] == ["src/menhir/services/ghost.py"]
    assert payload["remove_now_owned"] == [OWNED]
    assert {"path": rel, "reason": "Unassigned pending subsection mapping (P5)."} in payload["entries"]

    assert cli_main(["--root", str(root), "baseline-proposal", "--format", "json"]) == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["add"] == [rel]
    assert (root / ".agent/audit/baseline.json").read_bytes() == before


def test_scope_shows_callers_tests_and_invariants(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    scope = build_scope(build_inventory(root), "S1.3.5")
    assert scope["callers_to_inspect"] == [OTHER]
    assert scope["static_importers"] == {OWNED: [OTHER]}
    assert scope["tests"] == ["tests/test_owned.py"]
    assert scope["invariants"] and scope["invariants"][0]["text"]


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "validate"]) == 0
    capsys.readouterr()
    assert cli_main(["--root", str(root), "scope", "S9.9.9"]) == 2
    assert "unknown unit" in capsys.readouterr().err
    mutate_unit(root, "S1.3.5", lambda u: u.__setitem__("tests", ["tests/test_missing.py"]))
    assert cli_main(["--root", str(root), "validate"]) == 1
    out = capsys.readouterr().out
    assert "tests/test_missing.py" in out
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["--root", str(root), "bogus-command"])
    assert excinfo.value.code == 2


def add_taxonomy_codes(root: Path, *codes: str) -> None:
    taxonomy = load_json(root, ".agent/audit/taxonomy.json")
    for code in codes:
        taxonomy["audits"].append({"code": code, "name": f"Synthetic {code}"})
    save_json(root, ".agent/audit/taxonomy.json", taxonomy)
    stage(root, ".agent/audit/taxonomy.json")


def test_x_code_must_be_assigned_or_excluded(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_taxonomy_codes(root, "X01")
    assert_diag(diags_for(root), value="X01", action_contains="Assign the audit or record an exclusion")

    mutate_unit(root, "S1.3.5", lambda u: u["audits"].append("X01"))
    mutate_unit(root, "S3.5.1", lambda u: u["audits"].append("X01"))
    assert diags_for(root) == []


def test_x_code_exclusion_needs_reason(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    add_taxonomy_codes(root, "X01")
    mutate_unit(root, "S1.3.5", lambda u: u["audits"].append("X01"))

    def exclude(reason: str) -> Callable[[dict[str, Any]], None]:
        return lambda u: u["exclusions"].append({"audit": "X01", "reason": reason})

    mutate_unit(root, "S3.5.1", exclude("Synthetic unit never copies memory text."))
    assert diags_for(root) == []

    mutate_unit(root, "S3.5.1", lambda u: u["exclusions"].pop())
    mutate_unit(root, "S3.5.1", exclude(""))
    assert_diag(diags_for(root), value="X01", action_contains="nonempty reason")


@pytest.mark.parametrize("bad", ["Y01", "X1", "X001", "x01"])
def test_malformed_audit_code_rejected(tmp_path: Path, bad: str) -> None:
    root = build_repo(tmp_path / "taxonomy")
    taxonomy = load_json(root, ".agent/audit/taxonomy.json")
    taxonomy["audits"].append({"code": bad, "name": "Malformed"})
    save_json(root, ".agent/audit/taxonomy.json", taxonomy)
    stage(root, ".agent/audit/taxonomy.json")
    assert_diag(diags_for(root), value=bad, action_contains="must match Axx or Xxx")

    root = build_repo(tmp_path / "unit")
    mutate_unit(root, "S1.3.5", lambda u: u["audits"].append(bad))
    assert_diag(diags_for(root), value=bad, action_contains="audit codes such as A01 or X01")


@pytest.mark.section_audit_live
class TestRealRegistry:
    def test_real_registry_validates(self) -> None:
        inventory = build_inventory(REPO_ROOT)
        assert validate_registry(inventory) == []

    def test_expected_parent_set(self) -> None:
        data = load_registry(build_inventory(REPO_ROOT))
        assert data.parents == EXPECTED_PARENTS

    def test_seeded_units_and_denominator(self) -> None:
        inventory = build_inventory(REPO_ROOT)
        data = load_registry(inventory)
        assert {"S1.1.3", "S1.1.7", "S1.1.8", "S1.1.9", "S1.1.10", "S1.2.3", "S1.2.5", "S1.2.6", "S1.2.7", "S1.2.8", "S1.2.9", "S1.2.10", "S1.3.6", "S1.3.7", "S1.3.8", "S1.3.9", "S1.3.11", "S1.3.12", "S1.4.1", "S1.4.2", "S1.5.1", "S1.5.2", "S1.5.3", "S1.5.4", "S1.5.5", "S1.5.6", "S1.5.7", "S1.6.1", "S1.6.2", "S1.6.3", "S1.6.4", "S1.6.5", "S1.6.6", "S1.6.7", "S1.6.8", "S1.7.1", "S1.7.2", "S1.7.3", "S1.7.4", "S1.8.1", "S1.8.2", "S1.8.3", "S1.8.4", "S1.8.5", "S1.8.6", "S1.9.1", "S1.9.2", "S1.9.3", "S1.9.4", "S1.9.5", "S2.1.1", "S2.1.2", "S2.1.3", "S2.1.4", "S2.1.5", "S2.1.6", "S2.2.1", "S2.2.2", "S2.2.3", "S2.2.4", "S2.2.5", "S2.2.6", "S2.2.7", "S2.2.8", "S2.2.9", "S2.2.10", "S2.3.1", "S2.3.2", "S2.3.3", "S2.3.4", "S2.3.5", "S2.3.6", "S3.1.1", "S3.1.2", "S3.1.4", "S3.1.5", "S3.2.1", "S3.2.2", "S3.2.3", "S3.2.4", "S3.3.1", "S3.3.2", "S3.3.3", "S3.3.4", "S3.3.5", "S3.3.6", "S3.3.7", "S3.4.1", "S3.4.2", "S3.4.3", "S3.5.2", "S3.5.3", "S3.5.4", "S3.5.5", "S3.5.6", "S3.5.7", "S3.5.8", "S3.5.9", "S3.5.10", "S3.6.1", "S3.6.2", "S3.6.3", "S4.1.1", "S4.1.2", "S4.1.3", "S4.1.4", "S4.1.5", "S4.1.6", "S4.1.7", "S4.2.1", "S4.2.2", "S4.2.3", "S4.2.4", "S4.2.5", "S4.2.6", "S4.3.1", "S4.3.2", "S4.3.3", "S4.3.4", "S4.3.5", "S4.3.6", "S4.3.7", "S5.1.1", "S5.1.2", "S5.1.3", "S5.1.4", "S5.1.5", "S5.2.1", "S5.2.2", "S5.2.3", "S5.3.1", "S5.3.2", "S5.3.3", "S5.3.4", "S6.1.1", "S6.1.10", "S6.1.2", "S6.1.3", "S6.1.4", "S6.1.5", "S6.1.6", "S6.1.7", "S6.1.8", "S6.1.9", "S6.2.1", "S6.2.2", "S6.2.3", "S6.2.4", "S6.2.5", "S6.3.1", "S6.3.10", "S6.3.2", "S6.3.3", "S6.3.4", "S6.3.5", "S6.3.9", "S6.4.1", "S6.4.2", "S6.4.3", "S6.4.4", "S6.4.5", "S6.4.6", "S6.4.7", "S6.4.8", "S7.1.1", "S7.1.2", "S7.1.3", "S7.1.4", "S7.1.5", "S7.1.6", "S7.1.7", "S7.1.8", "S7.2.1", "S7.2.2", "S7.2.3", "S7.2.4", "S7.2.5", "S7.2.6", "S7.2.7", "S7.2.8", "S7.2.9", "S7.3.1", "S7.3.2", "S7.3.3", "S7.3.4", "S7.3.5", "S7.3.6"} <= set(data.units_by_id)
        owned: set[str] = set()
        for unit in data.units_by_id.values():
            owned.update(unit["owns"])
        baseline = data.baseline
        assert isinstance(baseline, dict)
        baseline_paths = {entry["path"] for entry in baseline["entries"]}
        source = set(inventory.source_python())
        assert owned.isdisjoint(baseline_paths)
        assert owned | baseline_paths == source
        assert len(owned) >= 3
        assert len(baseline_paths) == len(source) - len(owned)

    def test_taxonomy_covers_plan_codes(self) -> None:
        data = load_registry(build_inventory(REPO_ROOT))
        assert isinstance(data.taxonomy, dict)
        assert [a["code"] for a in data.taxonomy["audits"]] == [
            *(f"A{i:02d}" for i in range(1, 16)),
            "X01",
            "X02",
            "X03",
        ]
        assert [e["id"] for e in data.taxonomy["end_to_end_paths"]] == [f"E{i:02d}" for i in range(1, 11)]
        assert data.taxonomy["reachability"] == [
            "LIVE", "OPT_IN", "CONDITIONAL", "SHADOW", "TEST_ONLY", "BENCH_ONLY",
            "UNWIRED", "INERT", "SUPERSEDED", "ORPHANED", "RETIRED", "UNKNOWN",
        ]

    @pytest.mark.parametrize("unit_id", ["S1.1.3", "S1.1.7", "S1.1.8", "S1.1.9", "S1.1.10", "S1.2.3", "S1.2.5", "S1.2.6", "S1.2.7", "S1.2.8", "S1.2.9", "S1.2.10", "S1.3.6", "S1.3.7", "S1.3.8", "S1.3.9", "S1.3.11", "S1.3.12", "S1.4.1", "S1.4.2", "S1.5.1", "S1.5.2", "S1.5.3", "S1.5.4", "S1.5.5", "S1.5.6", "S1.5.7", "S1.6.1", "S1.6.2", "S1.6.3", "S1.6.4", "S1.6.5", "S1.6.6", "S1.6.7", "S1.6.8", "S1.7.1", "S1.7.2", "S1.7.3", "S1.7.4", "S1.8.1", "S1.8.2", "S1.8.3", "S1.8.4", "S1.8.5", "S1.8.6", "S1.9.1", "S1.9.2", "S1.9.3", "S1.9.4", "S1.9.5", "S2.1.1", "S2.1.2", "S2.1.3", "S2.1.4", "S2.1.5", "S2.1.6", "S2.2.1", "S2.2.2", "S2.2.3", "S2.2.4", "S2.2.5", "S2.2.6", "S2.2.7", "S2.2.8", "S2.2.9", "S2.2.10", "S2.3.1", "S2.3.2", "S2.3.3", "S2.3.4", "S2.3.5", "S2.3.6", "S3.1.1", "S3.1.2", "S3.1.4", "S3.1.5", "S3.2.1", "S3.2.2", "S3.2.3", "S3.2.4", "S3.3.1", "S3.3.2", "S3.3.3", "S3.3.4", "S3.3.5", "S3.3.6", "S3.3.7", "S3.4.1", "S3.4.2", "S3.4.3", "S3.5.2", "S3.5.3", "S3.5.4", "S3.5.5", "S3.5.6", "S3.5.7", "S3.5.8", "S3.5.9", "S3.5.10", "S3.6.1", "S3.6.2", "S3.6.3", "S4.1.1", "S4.1.2", "S4.1.3", "S4.1.4", "S4.1.5", "S4.1.6", "S4.1.7", "S4.2.1", "S4.2.2", "S4.2.3", "S4.2.4", "S4.2.5", "S4.2.6", "S4.3.1", "S4.3.2", "S4.3.3", "S4.3.4", "S4.3.5", "S4.3.6", "S4.3.7", "S5.1.1", "S5.1.2", "S5.1.3", "S5.1.4", "S5.1.5", "S5.2.1", "S5.2.2", "S5.2.3", "S5.3.1", "S5.3.2", "S5.3.3", "S5.3.4", "S6.1.1", "S6.1.10", "S6.1.2", "S6.1.3", "S6.1.4", "S6.1.5", "S6.1.6", "S6.1.7", "S6.1.8", "S6.1.9", "S6.2.1", "S6.2.2", "S6.2.3", "S6.2.4", "S6.2.5", "S6.3.1", "S6.3.10", "S6.3.2", "S6.3.3", "S6.3.4", "S6.3.5", "S6.3.9", "S6.4.1", "S6.4.2", "S6.4.3", "S6.4.4", "S6.4.5", "S6.4.6", "S6.4.7", "S6.4.8", "S7.1.1", "S7.1.2", "S7.1.3", "S7.1.4", "S7.1.5", "S7.1.6", "S7.1.7", "S7.1.8", "S7.2.1", "S7.2.2", "S7.2.3", "S7.2.4", "S7.2.5", "S7.2.6", "S7.2.7", "S7.2.8", "S7.2.9", "S7.3.1", "S7.3.2", "S7.3.3", "S7.3.4", "S7.3.5", "S7.3.6"])
    def test_real_scopes_show_evidence(self, unit_id: str) -> None:
        inventory = build_inventory(REPO_ROOT)
        scope = build_scope(inventory, unit_id)
        # Staging does not call promotion and the labs have only script callers.
        assert bool(scope["callers_to_inspect"]) == (unit_id not in {"S1.5.7", "S6.3.9"}), unit_id
        assert scope["tests"], unit_id
        assert scope["invariants"], unit_id
        for test_path in scope["tests"]:
            assert test_path in inventory.tracked
