"""Build tiny synthetic Git repositories with a valid section-audit registry."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TAXONOMY_CODES = ("A01", "A02", "A11")
OWNED = "src/menhir/services/owned.py"
OTHER = "src/menhir/services/other.py"
AUTHORITY = "src/menhir/domain/authority.py"
BASELINE_REASON = "Unassigned pending subsection mapping (P5)."


def run_git(root: Path, *args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
    return result.stdout


def write_file(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def load_json(root: Path, rel: str) -> Any:
    return json.loads((root / rel).read_text(encoding="utf-8"))


def save_json(root: Path, rel: str, obj: Any) -> None:
    write_file(root, rel, json.dumps(obj, indent=2, sort_keys=True) + "\n")


def stage(root: Path, *rels: str) -> None:
    run_git(root, "add", "--", *rels)


def commit_all(root: Path, message: str) -> str:
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", message)
    return run_git(root, "rev-parse", "HEAD").strip()


def head_sha(root: Path) -> str:
    return run_git(root, "rev-parse", "HEAD").strip()


def make_unit(
    unit_id: str,
    parent: str,
    *,
    owns: list[str],
    watches: list[str] | None = None,
    entry_points: list[str] | None = None,
    tests: list[str] | None = None,
    audits: list[str] | None = None,
) -> dict[str, Any]:
    assigned = list(audits or ["A01"])
    return {
        "schema": 1,
        "id": unit_id,
        "title": f"Synthetic unit {unit_id}",
        "responsibility": "Synthetic responsibility for tests.",
        "parent": parent,
        "risk": "low",
        "owns": owns,
        "watches": watches or [],
        "entry_points": entry_points or [],
        "tests": tests or [],
        "invariants": [{"id": "I1", "text": f"Synthetic invariant for {unit_id}."}],
        "audits": assigned,
        "related": [],
        "exclusions": [
            {"audit": code, "reason": "Not in synthetic pilot scope."}
            for code in TAXONOMY_CODES
            if code not in assigned
        ],
    }


def taxonomy() -> dict[str, Any]:
    return {
        "schema": 1,
        "audits": [
            {"code": code, "name": f"Synthetic {code}"} for code in TAXONOMY_CODES
        ],
        "reachability": ["LIVE", "UNKNOWN"],
        "end_to_end_paths": [
            {"id": "E01", "trace": "a -> b", "challenge": "synthetic", "units": []}
        ],
    }


def build_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    run_git(root, "init", "-q")
    run_git(root, "config", "user.email", "section-audit-tests@example.invalid")
    run_git(root, "config", "user.name", "Section Audit Tests")
    run_git(root, "config", "commit.gpgsign", "false")

    write_file(
        root,
        ".agent/work-sections.md",
        "# Synthetic work sections\n\n"
        "### S1.3 Lifecycle (synthetic)\n\n"
        "### S3.5 Authority (synthetic)\n\n"
        "### S8.1 Opt-in (synthetic)\n",
    )
    write_file(root, "src/menhir/__init__.py", "")
    write_file(root, "src/menhir/services/__init__.py", "")
    write_file(
        root,
        OWNED,
        '"""Owned synthetic module."""\n\n\n'
        "def run_owned() -> int:\n    return 1\n\n\n"
        "class Worker:\n    def run(self) -> int:\n        return 2\n",
    )
    write_file(
        root,
        OTHER,
        '"""Unassigned synthetic module; statically imports the owned one."""\n\n'
        "from menhir.services.owned import run_owned\n\n\n"
        "def helper() -> int:\n    return run_owned()\n",
    )
    write_file(
        root,
        AUTHORITY,
        '"""Synthetic authority module."""\n\n\ndef decide() -> bool:\n    return True\n',
    )
    write_file(root, "src/menhir/data.txt", "runtime resource\n")
    write_file(root, "scripts/tool.py", '"""Synthetic script."""\n')
    write_file(root, ".github/workflows/tests.yml", "name: synthetic\n")
    write_file(root, "tests/test_owned.py", "def test_owned() -> None:\n    assert True\n")
    write_file(root, "tests/test_authority.py", "def test_authority() -> None:\n    assert True\n")

    save_json(root, ".agent/audit/taxonomy.json", taxonomy())
    save_json(root, ".agent/audit/history.json", {"schema": 1, "retired": []})
    save_json(
        root,
        ".agent/audit/units/S1.3.5.json",
        make_unit(
            "S1.3.5",
            "S1.3",
            owns=[OWNED],
            watches=[OTHER],
            entry_points=[OWNED, "src/menhir/services/owned.py#Worker.run"],
            tests=["tests/test_owned.py"],
            audits=["A01"],
        ),
    )
    save_json(
        root,
        ".agent/audit/units/S3.5.1.json",
        make_unit(
            "S3.5.1",
            "S3.5",
            owns=[AUTHORITY],
            entry_points=["src/menhir/domain/authority.py#decide"],
            tests=["tests/test_authority.py"],
            audits=["A02", "A11"],
        ),
    )
    baseline_paths = sorted(
        path
        for path in (
            "src/menhir/__init__.py",
            "src/menhir/services/__init__.py",
            OTHER,
        )
    )
    save_json(
        root,
        ".agent/audit/baseline.json",
        {
            "schema": 1,
            "base_ref": "0" * 40,
            "entries": [
                {"path": path, "reason": BASELINE_REASON} for path in baseline_paths
            ],
        },
    )
    commit_all(root, "synthetic base")
    baseline = load_json(root, ".agent/audit/baseline.json")
    baseline["base_ref"] = head_sha(root)
    save_json(root, ".agent/audit/baseline.json", baseline)
    commit_all(root, "synthetic baseline ref")
    return root
