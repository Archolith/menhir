"""Candidate-list tests for the unwired subcommand over synthetic histories."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.section_audit.__main__ import main as cli_main
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import load_registry
from scripts.section_audit.unwired import NOTE, build_unwired

from ._factory import (
    AUTHORITY,
    OTHER,
    OWNED,
    build_repo,
    commit_all,
    head_sha,
    load_json,
    save_json,
    write_file,
)


def make_case(
    tmp_path: Path,
    owned_source: str,
    *,
    files: dict[str, str] | None = None,
    raw_files: dict[str, bytes] | None = None,
) -> Path:
    root = build_repo(tmp_path)
    write_file(root, OWNED, owned_source)
    write_file(root, OTHER, '"""Other production module."""\n')
    for rel, content in (files or {}).items():
        write_file(root, rel, content)
    for rel, content in (raw_files or {}).items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    commit_all(root, "unwired case")
    return root


def candidates_for(root: Path, *units: str) -> list[dict[str, object]]:
    inventory = build_inventory(root)
    registry = load_registry(inventory)
    unit_ids = list(units) if units else sorted(registry.units_by_id)
    payload = build_unwired(inventory, registry, unit_ids)
    raw = payload.get("candidates")
    assert isinstance(raw, list)
    return [item for item in raw if isinstance(item, dict)]


def symbols_for(root: Path, *units: str) -> set[str]:
    return {str(candidate["symbol"]) for candidate in candidates_for(root, *units)}


def test_used_by_production_is_not_listed(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def used_by_production() -> int:\n    return 1\n",
        files={
            OTHER: (
                "from menhir.services.owned import used_by_production\n\n\n"
                "def call_it() -> int:\n    return used_by_production()\n"
            )
        },
    )
    assert candidates_for(root, "S1.3.5") == []


def test_used_only_by_tests_is_listed_with_tests_marker(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def tested_only() -> int:\n    return 1\n",
        files={
            "tests/test_owned.py": (
                "from menhir.services.owned import tested_only\n\n\n"
                "def test_uses() -> None:\n    assert tested_only() == 1\n"
            )
        },
    )
    assert candidates_for(root, "S1.3.5") == [
        {
            "unit": "S1.3.5",
            "symbol": f"{OWNED}#tested_only",
            "line": 1,
            "lines": 2,
            "decorators": [],
            "mentioned_by": "tests",
        }
    ]


def test_used_by_nothing_is_listed(tmp_path: Path) -> None:
    root = make_case(tmp_path, "def orphan() -> int:\n    return 1\n")
    candidates = candidates_for(root, "S1.3.5")
    assert [(c["symbol"], c["mentioned_by"]) for c in candidates] == [
        (f"{OWNED}#orphan", "nothing")
    ]


def test_recursion_only_is_listed(tmp_path: Path) -> None:
    source = (
        "def recurse(n: int) -> int:\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    return recurse(n - 1)\n"
    )
    root = make_case(tmp_path, source)
    assert [c["symbol"] for c in candidates_for(root, "S1.3.5")] == [
        f"{OWNED}#recurse"
    ]


def test_name_in_string_in_other_production_file_is_not_listed(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def string_use() -> str:\n    return 'x'\n",
        files={OTHER: '"""Other."""\n\nMESSAGE = "string_use is referenced by name"\n'},
    )
    assert candidates_for(root, "S1.3.5") == []


def test_name_in_comment_only_production_mention_is_not_listed(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def comment_use() -> int:\n    return 1\n",
        files={OTHER: "# comment_use is called dynamically elsewhere\nVALUE = 1\n"},
    )
    assert candidates_for(root, "S1.3.5") == []


def test_two_same_named_definitions_are_both_listed(tmp_path: Path) -> None:
    source = (
        "def dup() -> int:\n"
        "    return 1\n"
        "\n"
        "\n"
        "class Worker:\n"
        "    def dup(self) -> int:\n"
        "        return 2\n"
    )
    root = make_case(tmp_path, source)
    candidates = candidates_for(root, "S1.3.5")
    by_symbol = {str(c["symbol"]): c for c in candidates}
    assert by_symbol[f"{OWNED}#dup"]["mentioned_by"] == "nothing"
    assert by_symbol[f"{OWNED}#Worker.dup"]["mentioned_by"] == "nothing"


def test_same_named_definition_in_another_file_is_not_use(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def dup() -> int:\n    return 1\n",
        files={
            OTHER: "class Worker:\n    def dup(self) -> int:\n        return 2\n",
            "tests/test_fake.py": "class Fake:\n    def dup(self) -> int:\n        return 3\n",
        },
    )
    assert [(c["symbol"], c["mentioned_by"]) for c in candidates_for(root, "S1.3.5")] == [
        (f"{OWNED}#dup", "nothing")
    ]


def test_decorated_function_reports_decorators_and_lines(tmp_path: Path) -> None:
    source = (
        "def register(fn):\n"
        "    return fn\n"
        "\n"
        "\n"
        "@register\n"
        "@mark\n"
        "def decorated() -> int:\n"
        "    return 1\n"
    )
    root = make_case(tmp_path, source)
    candidates = candidates_for(root, "S1.3.5")
    by_symbol = {str(c["symbol"]): c for c in candidates}
    decorated = by_symbol[f"{OWNED}#decorated"]
    assert decorated["line"] == 7
    assert decorated["lines"] == 4
    assert decorated["decorators"] == ["register", "mark"]
    assert decorated["mentioned_by"] == "nothing"
    assert f"{OWNED}#register" not in by_symbol


def test_dunder_names_are_skipped(tmp_path: Path) -> None:
    source = (
        "class Service:\n"
        "    def __init__(self) -> None:\n"
        "        pass\n"
        "\n"
        "    def __call__(self) -> None:\n"
        "        pass\n"
        "\n"
        "    def visible(self) -> None:\n"
        "        pass\n"
        "\n"
        "\n"
        "def __helper__() -> None:\n"
        "    pass\n"
    )
    root = make_case(tmp_path, source)
    symbols = symbols_for(root, "S1.3.5")
    assert f"{OWNED}#Service" in symbols
    assert f"{OWNED}#Service.visible" in symbols
    assert not any("__init__" in symbol or "__call__" in symbol or "__helper__" in symbol for symbol in symbols)


def test_async_function_and_class_method_are_found(tmp_path: Path) -> None:
    source = (
        "async def fetch() -> int:\n"
        "    return 1\n"
        "\n"
        "\n"
        "class Loader:\n"
        "    async def load(self) -> int:\n"
        "        return 2\n"
    )
    root = make_case(tmp_path, source)
    candidates = candidates_for(root, "S1.3.5")
    by_symbol = {str(c["symbol"]): c for c in candidates}
    assert by_symbol[f"{OWNED}#fetch"]["line"] == 1
    assert by_symbol[f"{OWNED}#fetch"]["lines"] == 2
    assert by_symbol[f"{OWNED}#Loader"]["mentioned_by"] == "nothing"
    assert by_symbol[f"{OWNED}#Loader.load"]["line"] == 6
    assert by_symbol[f"{OWNED}#Loader.load"]["lines"] == 2


def test_docs_markdown_and_changelog_mentions_count_as_nothing(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def documented() -> int:\n    return 1\n",
        files={
            "docs/guide.md": "documented is described here\n",
            "docs/example.py": "documented = None\n",
            "README.md": "documented\n",
            "changelog.d/123.md": "documented\n",
        },
    )
    assert [(c["symbol"], c["mentioned_by"]) for c in candidates_for(root, "S1.3.5")] == [
        (f"{OWNED}#documented", "nothing")
    ]


def test_non_utf8_tracked_file_is_skipped_without_error(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def binary_used() -> int:\n    return 1\n",
        raw_files={"src/menhir/services/blob.bin": b"\xff\xfebinary_used\x00"},
    )
    assert symbols_for(root, "S1.3.5") == {f"{OWNED}#binary_used"}

    broken_owned = make_case(
        tmp_path / "broken-owned",
        "",
        raw_files={OWNED: b"\xff\xfe\x00"},
    )
    assert candidates_for(broken_owned, "S1.3.5") == []


def test_cli_unknown_unit_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(tmp_path, "def orphan() -> int:\n    return 1\n")
    assert cli_main(["--root", str(root), "unwired", "S9.9.9"]) == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "S9.9.9" in captured.err
    assert "S1.3.5" in captured.err


def test_cli_no_candidates_exits_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(
        tmp_path,
        "def used_here() -> int:\n    return 1\n",
        files={
            OTHER: (
                "from menhir.services.owned import used_here\n\n\n"
                "def call_it() -> int:\n    return used_here()\n"
            )
        },
    )
    assert cli_main(["--root", str(root), "unwired", "S1.3.5"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(NOTE + "\n\n")
    assert "No candidates." in out
    assert cli_main(["--root", str(root), "unwired", "S1.3.5", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == []


def test_cli_json_is_deterministic_and_has_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(tmp_path, "def orphan() -> int:\n    return 1\n")
    args = ["--root", str(root), "unwired", "--format", "json"]
    assert cli_main(args) == 0
    first = capsys.readouterr().out
    assert cli_main(args) == 0
    second = capsys.readouterr().out
    assert first == second
    payload = json.loads(first)
    assert payload["note"] == NOTE
    assert payload["ref"] is None
    assert payload["candidates"]
    assert {candidate["unit"] for candidate in payload["candidates"]} == {"S1.3.5", "S3.5.1"}


def test_cli_text_starts_with_note_and_formats_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(
        tmp_path,
        "def orphan() -> int:\n    return 1\n",
        files={"tests/test_owned.py": "from menhir.services.owned import orphan\n"},
    )
    assert cli_main(["--root", str(root), "unwired", "S1.3.5"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == NOTE
    assert lines[1] == ""
    assert lines[2] == "S1.3.5"
    assert lines[3].startswith(f"  {OWNED}#orphan line 1 (2 lines) ")
    assert lines[3].endswith("used by: tests")


def test_cli_text_omits_units_without_candidates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(
        tmp_path,
        "def used_here() -> int:\n    return 1\n",
        files={
            OTHER: (
                "from menhir.services.owned import used_here\n\n\n"
                "def call_it() -> int:\n    return used_here()\n"
            )
        },
    )
    assert cli_main(["--root", str(root), "unwired"]) == 0
    out = capsys.readouterr().out
    assert "S1.3.5" not in out
    assert "S3.5.1" in out
    assert f"{AUTHORITY}#decide" in out


def test_cli_pinned_ref_reads_that_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(tmp_path, "def pinned() -> int:\n    return 1\n")
    pinned = head_sha(root)
    write_file(root, OWNED, "def later() -> int:\n    return 2\n")
    commit_all(root, "later owned version")
    assert cli_main(
        ["--root", str(root), "--ref", pinned, "unwired", "S1.3.5", "--format", "json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ref"] == pinned
    symbols = {candidate["symbol"] for candidate in payload["candidates"]}
    assert f"{OWNED}#pinned" in symbols
    assert f"{OWNED}#later" not in symbols


def test_cli_does_not_validate_registry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_case(
        tmp_path,
        "def orphan() -> int:\n    return 1\n",
        files={"src/menhir/services/unassigned.py": "VALUE = 1\n"},
    )
    assert cli_main(["--root", str(root), "unwired", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"]


def test_candidates_sorted_by_unit_path_and_line(tmp_path: Path) -> None:
    root = make_case(
        tmp_path,
        "def zeta() -> int:\n    return 1\n\n\ndef alpha() -> int:\n    return 2\n",
        files={"src/menhir/services/aaa.py": "def first() -> int:\n    return 0\n"},
    )
    rel = ".agent/audit/units/S1.3.5.json"
    unit = load_json(root, rel)
    unit["owns"] = sorted([OWNED, "src/menhir/services/aaa.py"])
    save_json(root, rel, unit)
    commit_all(root, "unit owns two files")
    candidates = candidates_for(root)
    keys = [
        (str(candidate["unit"]), str(candidate["symbol"]).split("#", 1)[0], int(candidate["line"]))
        for candidate in candidates
    ]
    assert keys == sorted(keys)
    unit_candidates = [c for c in candidates if c["unit"] == "S1.3.5"]
    assert [c["symbol"] for c in unit_candidates] == [
        "src/menhir/services/aaa.py#first",
        f"{OWNED}#zeta",
        f"{OWNED}#alpha",
    ]
