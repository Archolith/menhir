"""Inventory contract tests over temporary Git repositories (P1)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ._factory import (
    OTHER,
    OWNED,
    ROOT,
    build_repo,
    commit_all,
    head_sha,
    make_unit,
    run_git,
    save_json,
    stage,
    write_file,
)
from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.inventory import (
    GitEvidenceError,
    _parse_cat_file_batch,
    build_inventory,
    prefetch_tracked,
    read_tracked_text,
)
from scripts.section_audit.registry import load_registry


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


class _RunCounter:
    """Wrap ``subprocess.run`` to record cat-file calls and their stdin."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[list[str], bytes | None]] = []
        real = subprocess.run

        def wrapped(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "cat-file" in cmd:
                raw = kwargs.get("input")
                self.calls.append((list(cmd), raw if isinstance(raw, bytes) else None))
            return real(cmd, *args, **kwargs)  # type: ignore[call-overload,no-any-return]

        monkeypatch.setattr(subprocess, "run", wrapped)


def test_cached_pinned_read_differs_from_edited_working_tree(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    pinned = build_inventory(root, ref=head_sha(root))
    prefetch_tracked(pinned, [OWNED])
    original = read_tracked_text(pinned, OWNED)
    write_file(root, OWNED, '"""Edited."""\n')
    local = build_inventory(root)
    prefetch_tracked(local, [OWNED])  # a working-tree inventory is never cached
    assert read_tracked_text(local, OWNED) == '"""Edited."""\n'
    assert read_tracked_text(pinned, OWNED) == original
    assert "Edited" not in original


def test_pinned_registry_load_uses_constant_batch_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = build_repo(tmp_path)
    counter = _RunCounter(monkeypatch)
    load_registry(build_inventory(root, ref=head_sha(root)))
    assert len(counter.calls) == 1 and "--batch" in counter.calls[0][0]
    for index in range(5):
        save_json(
            root,
            f".agent/audit/units/S8.1.{index + 1}.json",
            make_unit(f"S8.1.{index + 1}", "S8.1", owns=[], audits=["A01"]),
        )
    commit_all(root, "more units")
    counter.calls.clear()
    load_registry(build_inventory(root, ref=head_sha(root)))
    assert len(counter.calls) == 1
    assert len((counter.calls[0][1] or b"").split()) == 5  # only the new blobs
    save_json(root, ".agent/audit/units/S8.1.1.json", make_unit("S8.1.1", "S8.1", owns=[], audits=["A01", "A02"]))
    commit_all(root, "change one unit")
    counter.calls.clear()
    load_registry(build_inventory(root, ref=head_sha(root)))
    assert len(counter.calls) == 1
    assert len((counter.calls[0][1] or b"").split()) == 1


def test_pinned_read_errors_are_unchanged_by_the_cache(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    (root / "src/menhir/services/binary.py").write_bytes(b"\xff\xfe\x00bad")
    commit_all(root, "binary file")
    pinned = build_inventory(root, ref=head_sha(root))
    prefetch_tracked(pinned, ["src/menhir/services/binary.py", "no/such/file.py"])
    with pytest.raises(GitEvidenceError, match="not UTF-8"):
        read_tracked_text(pinned, "src/menhir/services/binary.py")
    with pytest.raises(GitEvidenceError):
        read_tracked_text(pinned, "no/such/file.py")


def test_batch_reads_round_trip_awkward_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = build_repo(tmp_path)
    contents = {
        "src/menhir/services/nonl.py": "x = 1",
        "src/menhir/services/empty.py": "",
        "src/menhir/services/trick.py": f"{'a' * 40} blob 3\nabc\n{'b' * 40} missing\n",
        "src/menhir/services/crlf.py": "a\r\nb\r\n\r\n",
    }
    run_git(root, "config", "core.autocrlf", "false")
    for rel, text in contents.items():
        (root / rel).write_bytes(text.encode("utf-8"))
    commit_all(root, "awkward files")
    pinned = build_inventory(root, ref=head_sha(root))
    counter = _RunCounter(monkeypatch)
    prefetch_tracked(pinned, list(contents))
    for rel, text in contents.items():
        assert read_tracked_text(pinned, rel) == text
    assert len(counter.calls) == 1  # every read came from the batch


def test_submodule_commit_message_cannot_forge_a_cached_file(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    victim = build_inventory(root, ref=head_sha(root)).blobs[OWNED]
    forged = "forged = 1\n"
    run_git(root, "commit", "--allow-empty", "-m", f"x\n\n{victim} blob {len(forged)}\n{forged}")
    crafted = head_sha(root)
    # Git lists a submodule entry as a commit id. Try it alone and beside the real file.
    run_git(root, "update-index", "--add", "--cacheinfo", f"160000,{crafted},.agent/audit/units/link.json")
    run_git(root, "commit", "-m", "add submodule entry")
    pinned = build_inventory(root, ref=head_sha(root))
    assert pinned.blobs[".agent/audit/units/link.json"] == crafted
    prefetch_tracked(pinned, [".agent/audit/units/link.json"])
    prefetch_tracked(pinned, [".agent/audit/units/link.json", OWNED])
    assert "def run_owned" in read_tracked_text(pinned, OWNED)
    assert "forged" not in read_tracked_text(pinned, OWNED)


def test_batch_parser_skips_the_body_of_other_object_types() -> None:
    inner = b"b" * 40 + b" blob 3\nbad\n"
    data = b"a" * 40 + b" commit %d\n" % len(inner) + inner + b"\n" + b"c" * 40 + b" blob 2\nok\n"
    assert _parse_cat_file_batch(data) == {"c" * 40: b"ok"}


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
    # Record a symlink in the index directly so the test runs on Windows too.
    blob = run_git(root, "hash-object", "-w", "--stdin", input_text=OWNED).strip()
    run_git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},src/menhir/services/linked.py")
    inventory = build_inventory(root)
    assert inventory.tracked.get("src/menhir/services/linked.py") == "120000"
    assert "src/menhir/services/linked.py" in inventory.payload()["symlinked_tracked"]
    # Symlinks are not regular files, so they stay out of the source denominator.
    assert "src/menhir/services/linked.py" not in inventory.source_python()


def test_gitignored_files_are_not_untracked_candidates(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    write_file(root, ".gitignore", "ignored_new.py\n")
    write_file(root, "src/menhir/services/ignored_new.py", "VALUE = 1\n")
    write_file(root, "src/menhir/services/normal_new.py", "VALUE = 1\n")
    payload = build_inventory(root).payload()
    assert payload["untracked_source_candidates"] == ["src/menhir/services/normal_new.py"]


def test_missing_git_binary_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    root = build_repo(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert cli_main(["--root", str(root), "inventory"]) == 2
    assert "cannot run git" in capsys.readouterr().err


def test_cli_json_bytes_deterministic_across_processes(tmp_path: Path) -> None:
    root = build_repo(tmp_path)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [sys.executable, "-m", "scripts.section_audit", "--root", str(root), "inventory", "--format", "json"]
    first = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, check=True)
    second = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, check=True)
    assert first.stdout == second.stdout
    assert b"\r" not in first.stdout
