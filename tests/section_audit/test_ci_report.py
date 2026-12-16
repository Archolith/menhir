"""ci-report: report-only CI summary (P4 step 1). It must never fail a build."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ._factory import OTHER, OWNED, build_repo, commit_all, head_sha, load_json, run_git, save_json, write_file
from scripts.section_audit.__main__ import main as cli_main

ZEROS = "0" * 40


def _payload(tmp_path: Path, data: object, name: str = "event.json") -> str:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _run(
    root: Path, capsys: pytest.CaptureFixture[str], event: str, path: str | None, *extra: str
) -> tuple[int, str]:
    argv = ["--root", str(root), "ci-report", "--event-name", event, *extra]
    if path is not None:
        argv += ["--event-path", path]
    code = cli_main(argv)
    return code, capsys.readouterr().out


def _pr(tmp_path: Path, base: str, head: str, merge: str | None = None) -> str:
    pull_request: dict[str, object] = {"base": {"sha": base}, "head": {"sha": head}}
    if merge is not None:
        pull_request["merge_commit_sha"] = merge
    return _payload(tmp_path, {"pull_request": pull_request})


def test_pull_request_uses_head_sha_not_merge_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_file(root, OWNED, '"""Owned v2."""\n\ndef run_owned() -> int:\n    return 3\n')
    head = commit_all(root, "change owned")
    write_file(root, "src/menhir/services/merge_only.py", '"""Merge only."""\n')
    merge = commit_all(root, "synthetic merge commit")
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, base, head, merge))
    assert code == 0
    assert "## Section audit (report only)" in out
    assert f"head: {head}" in out
    assert merge not in out
    assert "merge_only.py" not in out
    assert "S1.3.5" in out
    assert "does not gate" in out


def test_merge_group_pair(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_file(root, OWNED, '"""Owned v3."""\n\ndef run_owned() -> int:\n    return 4\n')
    head = commit_all(root, "change owned")
    path = _payload(tmp_path, {"merge_group": {"base_sha": base, "head_sha": head}})
    code, out = _run(root, capsys, "merge_group", path)
    assert code == 0
    assert f"base: {base}" in out and f"head: {head}" in out


def test_push_with_zero_before_has_no_comparison(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    path = _payload(tmp_path, {"before": ZEROS, "after": head_sha(root)})
    code, out = _run(root, capsys, "push", path)
    assert code == 0
    assert "No comparison" in out
    assert "### impact" not in out
    assert "### validate at" in out


def test_push_with_real_pair_runs_impact(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    before = head_sha(root)
    write_file(root, OWNED, '"""Owned v4."""\n\ndef run_owned() -> int:\n    return 5\n')
    after = commit_all(root, "change owned")
    code, out = _run(root, capsys, "push", _payload(tmp_path, {"before": before, "after": after}))
    assert code == 0
    assert "### impact" in out and "modified: 1" in out


def test_workflow_dispatch_has_no_comparison(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    code, out = _run(root, capsys, "workflow_dispatch", None)
    assert code == 0
    assert "No comparison" in out
    assert "### impact" not in out
    assert "Result: valid" in out


@pytest.mark.parametrize("content", [None, "not json {", "[1, 2]"])
def test_missing_or_invalid_payload_is_a_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    root = build_repo(tmp_path)
    path = tmp_path / "event.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    code, out = _run(root, capsys, "pull_request", str(path))
    assert code == 0
    assert "Notice: No comparison" in out
    assert "### impact" not in out
    assert "Result: valid" in out


def test_unchanged_tree(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    sha = head_sha(root)
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, sha, sha))
    assert code == 0
    assert "Result: valid" in out and "Diagnostics: 0" in out
    assert "added: 0 | deleted: 0 | modified: 0" in out
    assert "Source Python:" in out and "Cells " in out


def test_new_unmapped_source_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    write_file(root, "src/menhir/services/brand_new.py", '"""New."""\n')
    head = commit_all(root, "add unmapped")
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, base, head))
    assert code == 0
    assert "Result: registry contract violations" in out
    assert "src/menhir/services/brand_new.py" in out
    assert "added: 1" in out


def test_removed_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    run_git(root, "rm", "-q", "--", OTHER)
    head = commit_all(root, "remove other")
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, base, head))
    assert code == 0
    assert "deleted: 1" in out
    assert f"  {OTHER}" in out


def test_valid_split_in_same_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    new_path = "src/menhir/services/owned_part.py"
    write_file(root, new_path, '"""Split out of owned."""\n')
    unit = load_json(root, ".agent/audit/units/S1.3.5.json")
    unit["owns"] = sorted([*unit["owns"], new_path])
    save_json(root, ".agent/audit/units/S1.3.5.json", unit)
    head = commit_all(root, "split owned")
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, base, head))
    assert code == 0
    assert "Result: valid" in out and "Diagnostics: 0" in out
    assert "added:" in out and new_path in out


def test_bad_mapping_owns_missing_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    base = head_sha(root)
    unit = load_json(root, ".agent/audit/units/S1.3.5.json")
    unit["owns"] = sorted([*unit["owns"], "src/menhir/services/does_not_exist.py"])
    save_json(root, ".agent/audit/units/S1.3.5.json", unit)
    head = commit_all(root, "bad mapping")
    code, out = _run(root, capsys, "pull_request", _pr(tmp_path, base, head))
    assert code == 0
    assert "Result: registry contract violations" in out
    assert "does_not_exist.py" in out


def test_diagnostics_are_capped_at_fifty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    for index in range(55):
        write_file(root, f"src/menhir/services/gen_{index:02d}.py", '"""Generated."""\n')
    commit_all(root, "many unmapped")
    code, out = _run(root, capsys, "workflow_dispatch", None)
    assert code == 0
    assert "Diagnostics: 55" in out
    assert "... 5 more" in out


def test_shallow_clone_missing_base_notice(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = build_repo(tmp_path / "src")
    base = run_git(source, "rev-parse", "HEAD~1").strip()
    clone = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", source.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    head = head_sha(clone)
    code, out = _run(clone, capsys, "pull_request", _pr(tmp_path, base, head))
    assert code == 0
    assert "fetch-depth: 0" in out
    assert "### impact" in out and "```text" not in out.split("### impact", 1)[1]
    assert "Result: valid" in out


def test_summary_is_appended_and_matches_stdout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    summary = tmp_path / "summary.md"
    summary.write_text("existing\n", encoding="utf-8")
    code, out = _run(root, capsys, "workflow_dispatch", None, "--summary", str(summary))
    assert code == 0
    assert summary.read_text(encoding="utf-8") == "existing\n" + out
    code2, out2 = _run(root, capsys, "workflow_dispatch", None, "--summary", str(summary))
    assert code2 == 0
    assert summary.read_text(encoding="utf-8") == "existing\n" + out + out2


def test_unwritable_summary_still_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = build_repo(tmp_path)
    code, out = _run(root, capsys, "workflow_dispatch", None, "--summary", str(tmp_path / "no_dir" / "s.md"))
    assert code == 0
    assert "Section audit (report only)" in out


def test_not_a_git_repo_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "plain"
    empty.mkdir()
    code, out = _run(empty, capsys, "workflow_dispatch", None)
    assert code == 0
    assert "Notice" in out
