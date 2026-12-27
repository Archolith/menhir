"""A project whose owner chose the folders to keep functions of. The other files are only mapped.

What a save stores is tested on both graph databases in
``tests/infrastructure/test_structure_folder_save_online.py``."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_symbols import clean_function_folders
from menhir.infrastructure.scan_memory import ScanMemory
from menhir.mcp.tools.recall.query_structure import _format_context, _format_overview, _format_symbols, _gap_lines

FILES = {
    "kernel/sched/core.py": "from lib.util import helper\n\ndef schedule():\n    return helper() + tick()\n\ndef tick(): ...\n",
    "kernel/fork.py": "from kernel.sched.core import schedule\n\ndef fork():\n    schedule()\n",
    "kernel_doc/build.py": "def build(): ...\n",
    "lib/util.py": "def helper(): ...\n",
    "drivers/net.py": "from kernel.sched.core import schedule\n\ndef send():\n    schedule()\n",
    "tests/test_core.py": "from kernel.sched.core import schedule\n\ndef test_schedule():\n    schedule()\n",
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for path, text in FILES.items():
        (tmp_path / "p" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "p" / path).write_text(text)
    return tmp_path / "p"


def _files_with_functions(root: Path, folders: list[str], **more: Any) -> set[str]:
    return {s.file_path for s in ProjectScanner().scan(root, function_folders=folders, **more).symbols}


def test_only_the_chosen_folders_keep_functions_and_every_file_is_mapped(root: Path) -> None:
    whole, scan = ProjectScanner().scan(root), ProjectScanner().scan(root, function_folders=["kernel"])
    assert {s.file_path for s in scan.symbols} == {"kernel/sched/core.py", "kernel/fork.py"}
    assert {(e.caller_path, e.callee_path) for e in scan.call_edges} == {
        ("kernel/fork.py::fork", "kernel/sched/core.py::schedule"),
        ("kernel/sched/core.py::schedule", "kernel/sched/core.py::tick"),
    }
    assert scan.truncated_symbol_files == [
        "drivers/net.py", "kernel_doc/build.py", "lib/util.py", "tests/test_core.py",
    ]
    assert not scan.partial_index
    assert (scan.imports, scan.test_edges, scan.name_uses is None) == (whole.imports, whole.test_edges, False)
    assert [f.rel_path for f in scan.files] == [f.rel_path for f in whole.files]


def test_the_function_limit_does_not_apply_to_chosen_folders(root: Path) -> None:
    assert _files_with_functions(root, [], max_symbols=2) == {"drivers/net.py", "kernel/fork.py"}
    assert _files_with_functions(root, ["kernel", "lib"], max_symbols=2) == {
        "kernel/fork.py", "kernel/sched/core.py", "lib/util.py",
    }
    assert _files_with_functions(root, ["."], max_symbols=2) == set(FILES)


def test_a_new_choice_is_a_new_scan_result(root: Path) -> None:
    """Without that, ingest would skip the project as unchanged."""
    def fingerprint(folders: list[str]) -> str:
        return ProjectScanner().scan(root, function_folders=folders).scan_fingerprint

    assert len({fingerprint(folders) for folders in ([], ["kernel"], ["kernel", "lib"], ["."])}) == 4
    assert fingerprint(["lib", "./kernel/"]) == fingerprint(["kernel", "lib"])
    assert fingerprint([]) == ProjectScanner().scan(root).scan_fingerprint


def test_a_remembered_scan_follows_the_choice(root: Path, tmp_path: Path) -> None:
    for folders in (["kernel"], ["lib", "drivers"], [], ["."], ["kernel/sched"]):
        remembered = ProjectScanner().scan(root, memory=ScanMemory(tmp_path / "m.db"), function_folders=folders)
        assert remembered == ProjectScanner().scan(root, function_folders=folders)


@pytest.mark.parametrize(("given", "clean"), [
    ([], []),
    (["kernel/", "./mm", "kernel"], ["kernel", "mm"]),
    (["kernel", "kernel/sched", "kernel_doc"], ["kernel", "kernel_doc"]),
    (["src\\core"], ["src/core"]),
    ([".", "mm"], ["."]),
])
def test_folders_are_stored_in_one_spelling(given: list[str], clean: list[str]) -> None:
    assert clean_function_folders(given) == clean


@pytest.mark.parametrize("folder", ["", " ", "/etc", "..", "../other", "a/../../b", "C:\\x"])
def test_a_folder_outside_the_project_is_refused(folder: str) -> None:
    with pytest.raises(ValueError, match="folders inside the project"):
        clean_function_folders([folder])


async def _chosen(root: Path, given: list[str] | None, stored: list[str]) -> list[str]:
    graph = SimpleNamespace(
        get_scan_folders=lambda project_id: {"function_folders": stored, "filled_folders": ["drivers"]}
    )
    provider = RuntimeProvider(SimpleNamespace(graph_adapter=graph), process_session=None)
    folders = await provider._scan_folders(str(root), given, "id")
    assert folders["filled_folders"] == ["drivers"]  # a choice never takes back what was filled in
    return folders["function_folders"]


@pytest.mark.asyncio
async def test_ingest_keeps_the_stored_choice_until_told_otherwise(root: Path) -> None:
    assert await _chosen(root, None, ["kernel"]) == ["kernel"]
    assert await _chosen(root, ["lib/"], ["kernel"]) == ["lib"]
    assert await _chosen(root, [], ["kernel"]) == []
    with pytest.raises(ValueError, match="no such folder in the project: kernell"):
        await _chosen(root, ["kernell", "lib"], [])


def _coverage(*folders: str) -> dict[str, Any]:
    return {"known": True, "partial_index": False, "files_symbols_truncated": 9, "function_folders": list(folders)}


def test_answers_say_which_folders_keep_functions() -> None:
    (line,) = _gap_lines({"coverage": _coverage("kernel", "mm"), "affected_tests": []})
    assert "only for kernel, mm" in line and "calls from the other folders are not listed" in line
    assert "function_folders" in line
    overview = _format_overview({"project": "p", "coverage": _coverage("kernel", "mm")})
    assert "functions: only those in kernel, mm" in overview
    many = _gap_lines({"coverage": _coverage(*map(str, range(13))), "affected_tests": []})[0]
    assert "9 and 3 more folders" in many


@pytest.mark.parametrize("folders", [(), (".",)])
def test_a_project_without_a_choice_reads_as_before(folders: tuple[str, ...]) -> None:
    (line,) = _gap_lines({"coverage": _coverage(*folders), "affected_tests": []})
    assert "a symbol cap was reached" in line and "function_folders" not in line
    assert "functions:" not in _format_overview({"project": "p", "coverage": _coverage(*folders)})


def test_a_file_without_kept_functions_does_not_read_as_empty() -> None:
    left_out = {"symbols": [], "truncated": True, "path": "drivers/net.py"}
    for answer in (_format_symbols(left_out, "drivers/net.py", "p"), _format_context(left_out)):
        assert "functions are kept only for other folders" in answer and "No symbols" not in answer
