"""Inventory contract tests over temporary Git repositories (P1)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ._factory import OTHER, OWNED, build_repo, commit_all, head_sha, run_git, stage, write_file
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.inventory import GitEvidenceError, build_inventory, read_tracked_text


def test_counts_categories_and_initializers(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    payload = build_inventory(root).payload()
    counts = payload["counts"]
    # owned.py, other.py, authority.py + two empty __init__.py files.
    assert counts["source_python"] == 5
    assert counts["package_initializers"] == 2
    assert counts["source_python_non_initializer"] == 3
    assert counts["source_non_python"] == 1
    assert counts["scripts_python"] == 1
    assert counts["tests_python"] == 2
    assert counts["workflow_files"] == 1
    assert payload["source_non_python"] == ["src/menhir/data.txt"]
    assert payload["workflow_files"] == [".github/workflows/tests.yml"]
    assert payload["untracked_source_candidates"] == []


def test_filenames_with_spaces_are_tracked_exactly(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    rel = "src/menhir/services/my file.py"
    write_file(root, rel, "VALUE = 1\n")
    stage(root, rel)
    payload = build_inventory(root).payload()
    assert rel in payload["source_python"]
    assert payload["counts"]["source_python"] == 6


def test_untracked_candidates_reported_separately(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_file(root, "src/menhir/services/new_module.py", "VALUE = 1\n")
    payload = build_inventory(root).payload()
    assert payload["untracked_source_candidates"] == ["src/menhir/services/new_module.py"]
    assert "src/menhir/services/new_module.py" not in payload["source_python"]
    # Staging makes it tracked, so it leaves the untracked report.
    stage(root, "src/menhir/services/new_module.py")
    payload = build_inventory(root).payload()
    assert payload["untracked_source_candidates"] == []
    assert payload["counts"]["source_python"] == 6


def test_staged_rename_and_pinned_read(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    head = head_sha(root)
    run_git(root, "mv", OTHER, "src/menhir/services/renamed.py")
    local = build_inventory(root)
    assert "src/menhir/services/renamed.py" in local.source_python()
    assert OTHER not in local.source_python()
    pinned = build_inventory(root, ref=head)
    assert OTHER in pinned.source_python()
    assert "src/menhir/services/renamed.py" not in pinned.source_python()
    assert pinned.ref == head


def test_deleted_file_leaves_pinned_tree_after_commit(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    run_git(root, "rm", "-q", OTHER)
    commit_all(root, "delete other")
    payload = build_inventory(root).payload()
    assert OTHER not in payload["source_python"]
    assert payload["counts"]["source_python"] == 4


def test_dirty_working_file_vs_pinned_read(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    head = head_sha(root)
    write_file(root, OWNED, '"""Dirty."""\n\ndef run_owned() -> int:\n    return 99\n')
    local = build_inventory(root)
    pinned = build_inventory(root, ref=head)
    assert "return 99" in read_tracked_text(local, OWNED)
    assert "return 99" not in read_tracked_text(pinned, OWNED)
    assert "def run_owned" in read_tracked_text(pinned, OWNED)


def test_json_payload_is_deterministic(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    first = json.dumps(build_inventory(root).payload(), indent=2, sort_keys=True)
    second = json.dumps(build_inventory(root).payload(), indent=2, sort_keys=True)
    assert first == second
    assert str(root) not in first


def test_cli_inventory_json_is_byte_identical_across_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "inventory", "--format", "json"]) == 0
    first = capsys.readouterr().out
    assert cli_main(["--root", str(root), "inventory", "--format", "json"]) == 0
    second = capsys.readouterr().out
    assert first == second
    assert json.loads(first)["counts"]["source_python"] == 5


def test_missing_git_evidence_raises_and_cli_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitEvidenceError):
        build_inventory(plain)
    assert cli_main(["--root", str(plain), "validate"]) == 2
    assert "error:" in capsys.readouterr().err


def test_unknown_ref_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    assert cli_main(["--root", str(root), "--ref", "no-such-ref-xyz", "validate"]) == 2
    assert "error:" in capsys.readouterr().err


def test_tracked_symlink_records_symlink_mode(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    link = root / "src/menhir/services/linked.py"
    try:
        os.symlink(root / OWNED, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks in this environment")
    stage(root, "src/menhir/services/linked.py")
    inventory = build_inventory(root)
    if inventory.tracked.get("src/menhir/services/linked.py") != "120000":
        pytest.skip("git recorded the symlink as a regular file on this platform")
    assert "src/menhir/services/linked.py" in inventory.payload()["symlinked_tracked"]
