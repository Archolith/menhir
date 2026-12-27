"""Which folders the background fill adds next, and what a scan with filled folders keeps.

The job itself runs against both graph databases in ``tests/infrastructure/test_structure_fill_online.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure import free_memory as memory_module
from menhir.infrastructure.free_memory import free_memory
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.scan_memory import ScanMemory, ScanStopped
from menhir.mcp.tools.recall.query_structure import (
    _format_context,
    _format_overview,
    _format_symbols,
    _gap_lines,
    _name_may_be_left_out,
)
from menhir.services import structure_fill
from menhir.services.structure_fill import _Guard, folders_asked_for, next_folders, recently_edited

SIZES = {
    "main.c": 2, "kernel/fork.c": 5, "kernel/sched/core.c": 5, "lib/util.c": 3,
    "drivers/top.c": 1, "drivers/net/a.c": 6, "drivers/net/b.c": 6, "drivers/gpu/x.c": 9, "drivers/usb/u.c": 4,
}


def _rounds(done: list[str], recent: list[str], piece: int, sizes: dict[str, int] = SIZES, users: dict[str, int] | None = None) -> list[list[str]]:
    rounds = []
    while done != ["."]:
        done = next_folders(sizes, done, recent, users or {}, piece)
        rounds.append(done)
        assert len(rounds) < 200
    return rounds


def test_folders_edited_last_come_first_and_the_rest_follow_by_name() -> None:
    assert _rounds([], ["lib/util.c", "drivers/usb/u.c"], 10) == [
        ["drivers/usb", "lib"],
        ["drivers/gpu", "drivers/usb", "lib"],
        ["drivers/gpu", "drivers/net", "drivers/usb", "lib"],
        ["drivers", "lib"],
        ["drivers", "kernel", "lib"],
        ["."],
    ]


def test_what_most_files_use_comes_before_the_rest() -> None:
    users = {"lib/util.c": 40, "kernel/fork.c": 50, "kernel/sched/core.c": 50, "drivers/net/a.c": 60}
    assert _rounds([], ["drivers/usb/u.c"], 10, users=users)[:3] == [
        ["drivers/usb", "lib"],  # by use for its size: 13 for each byte of lib, 10 of kernel, 5 of drivers/net
        ["drivers/usb", "kernel", "lib"],
        ["drivers/net", "drivers/usb", "kernel", "lib"],
    ]


def test_a_chosen_folder_is_not_added_again() -> None:
    assert next_folders(SIZES, ["kernel", "lib"], [], {}, 10) == ["drivers/gpu", "kernel", "lib"]
    assert next_folders(SIZES, ["."], [], {}, 10) == ["."]
    assert next_folders(SIZES, ["kernel/sched"], ["kernel/fork.c"], {}, 5) == ["kernel"]


def test_what_fits_in_one_piece_is_added_at_once() -> None:
    assert next_folders(SIZES, [], [], {}, 1000) == ["."]
    assert next_folders({"a/one.c": 50, "b/two.c": 1}, [], [], {}, 10) == ["a"]  # a folder is never cut in two


@pytest.mark.parametrize("piece", [1, 3, 7, 12, 40])
def test_every_round_adds_until_the_whole_project_is_filled(piece: int) -> None:
    sizes = {f"d{i % 4}/s{i % 9}/f{i}.c": i % 11 for i in range(120)} | {"top.c": 0}
    before: set[str] = set()
    for done in _rounds([], ["d3/s3/f3.c"], piece, sizes):
        filled = {path for path in sizes if structure_fill.lies_in_any(path, set(done))}
        assert before < filled
        before = filled
    assert before == set(sizes)


def test_git_says_which_files_were_edited_last(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    (tmp_path / "p").mkdir()
    git("init")
    for name in ("first.py", "second.py", "third.py"):
        (tmp_path / "p" / name).write_text("x = 1\n")
        git("add", ".")
        git("commit", "-m", name)
    (tmp_path / "outside.py").write_text("")
    git("add", ".")
    git("commit", "-m", "outside")
    (tmp_path / "p" / "second.py").write_text("x = 2\n")
    assert recently_edited(str(tmp_path / "p")) == ["second.py", "third.py", "first.py"]
    assert recently_edited(str(tmp_path / "nowhere")) == []


# -- a scan with filled folders ------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for path in ("a.py", "kernel/one.py", "kernel/deep/two.py", "lib/three.py", "net/four.py", "net/five.py"):
        (tmp_path / "p" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "p" / path).write_text("def f(): ...\ndef g(): f()\n")
    return tmp_path / "p"


def _kept(root: Path, **folders: Any) -> set[str]:
    return {s.file_path for s in ProjectScanner().scan(root, **folders).symbols}


def test_filling_a_folder_only_ever_adds_functions(root: Path) -> None:
    before = _kept(root, max_symbols=4)
    assert before == {"a.py", "kernel/one.py"}
    for filled in (["lib"], ["lib", "net"], ["kernel", "lib", "net"], ["."]):
        now = _kept(root, max_symbols=4, filled_folders=filled)
        assert before < now
        before = now
        if len(now) == 6:
            break
    assert len(before) == 6


def test_filled_folders_come_on_top_of_the_chosen_ones(root: Path) -> None:
    scan = ProjectScanner().scan(root, function_folders=["lib"], filled_folders=["kernel"])
    assert {s.file_path for s in scan.symbols} == {"kernel/one.py", "kernel/deep/two.py", "lib/three.py"}
    assert scan.folders_without_functions == [".", "net"]
    assert (scan.function_folders, scan.filled_folders) == (["lib"], ["kernel"])


def test_a_project_that_fits_is_scanned_as_before(root: Path) -> None:
    scan = ProjectScanner().scan(root)
    assert scan.folders_without_functions == [] == scan.filled_folders
    assert ProjectScanner().scan(root, max_symbols=4).folders_without_functions == ["kernel", "lib", "net"]
    prints = {
        ProjectScanner().scan(root, filled_folders=folders).scan_fingerprint
        for folders in ([], ["lib"], ["lib", "net"])
    }
    assert len(prints) == 3 and scan.scan_fingerprint in prints


def test_the_scan_asks_which_folders_to_fill(root: Path, tmp_path: Path) -> None:
    asked = []

    def fill(sizes: Any, chosen: list[str], filled: list[str], users: Any) -> list[str]:
        asked.append((dict(sizes), chosen, filled))
        assert not any(users.values())  # no file imports another
        return [*filled, "net/"]

    memory = ScanMemory(tmp_path / "m.db")
    scan = ProjectScanner().scan(root, function_folders=["lib"], filled_folders=["kernel"], fill=fill, memory=memory)
    ((sizes, chosen, filled),) = asked
    assert sizes == {path.relative_to(root).as_posix(): path.stat().st_size for path in root.rglob("*.py")}
    assert (chosen, filled, scan.filled_folders) == (["lib"], ["kernel"], ["kernel", "net"])
    assert scan == ProjectScanner().scan(root, function_folders=["lib"], filled_folders=["kernel", "net"])


def test_the_scan_counts_who_uses_a_file(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter")
    for path, text in {
        "include/api.h": "int shared(int a);\nint missing(void);\n",
        "lib/shared.c": "int shared(int a) { return a; }\nstatic int own(void) { return 1; }\n",
        "drv/one.c": '#include "../include/api.h"\nint one(void) { return shared(1); }\n',
        "drv/two.c": '#include "../include/api.h"\nint two(void) { return shared(2); }\n',
        "py/a.py": "def f(): ...\n",
        "py/b.py": "from py.a import f\n\ndef g(): f()\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    counted: dict[str, int] = {}

    def fill(sizes: Any, chosen: list[str], filled: list[str], users: Any) -> list[str]:
        counted.update({path: users.get(path, 0) for path in sizes})
        return filled

    ProjectScanner().scan(tmp_path, fill=fill)
    assert counted == {
        "include/api.h": 2, "lib/shared.c": 2, "drv/one.c": 0, "drv/two.c": 0, "py/a.py": 1, "py/b.py": 0,
    }


# -- stopping --------------------------------------------------------------------------------


def _guard(monkeypatch: pytest.MonkeyPatch, *, free: int | None = 1 << 40, newest: int = 1, stop: bool = False) -> _Guard:
    monkeypatch.setattr(structure_fill, "free_memory", lambda: free)
    graph = SimpleNamespace(get_scan_generation=lambda _: newest, begin_structure_scan=lambda _: 1)
    guard = _Guard(graph, SimpleNamespace(project_id="id"), lambda: stop)  # type: ignore[arg-type]
    guard.begin()
    return guard


def test_a_run_goes_on_while_nothing_is_in_the_way(monkeypatch: pytest.MonkeyPatch) -> None:
    _guard(monkeypatch)()
    _guard(monkeypatch, free=None)()  # the system does not say


@pytest.mark.parametrize(("state", "why"), [
    ({"newest": 2}, "other_scan"),
    ({"free": structure_fill.MEMORY_RESERVE - 1}, "memory"),
    ({"stop": True}, "stopping"),
])
def test_a_run_ends_in_the_middle_of_a_scan(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], why: str
) -> None:
    with pytest.raises(ScanStopped, match=why):
        ProjectScanner().scan(root, memory=ScanMemory(tmp_path / "m.db", stop=_guard(monkeypatch, **state)))
    with ScanMemory(tmp_path / "m.db") as after:  # free for the scan it made way for
        assert after.active


def test_a_piece_needs_room_for_the_whole_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _guard(monkeypatch, free=structure_fill.MEMORY_RESERVE + 1_000_000)
    guard.leave_memory(900_000)
    with pytest.raises(ScanStopped, match="memory"):
        guard.leave_memory(1_100_000)


def test_free_memory_is_what_the_system_or_the_container_has_left(tmp_path: Path) -> None:
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/meminfo").write_text("MemTotal:  9000 kB\nMemAvailable:    8000 kB\n")
    assert memory_module._linux(tmp_path) == 8000 * 1024
    group = tmp_path / "sys/fs/cgroup"
    group.mkdir(parents=True)
    (group / "memory.current").write_text("3000000\n")
    (group / "memory.stat").write_text("anon 5\ninactive_file 500000\n")
    (group / "memory.max").write_text("max\n")
    assert memory_module._linux(tmp_path) == 8000 * 1024
    (group / "memory.max").write_text("4000000\n")
    assert memory_module._linux(tmp_path) == 1_500_000
    shown = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:   10.\nPages active: 9.\nPages inactive:  5.\n"
    assert memory_module._macos_pages(shown) == 15 * 16384
    assert (free_memory() or 1) > 0


# -- answers ---------------------------------------------------------------------------------


def _coverage(**more: Any) -> dict[str, Any]:
    return {"known": True, "partial_index": False, "files_symbols_truncated": 9, **more}


def test_answers_name_the_folders_that_are_not_filled_in_yet() -> None:
    coverage = _coverage(filled_folders=["lib"], folders_without_functions=[".", "drivers", "net"])
    (line,) = _gap_lines({"coverage": coverage, "affected_tests": []})
    overview = _format_overview({"project": "p", "coverage": coverage})
    for text in (line, overview):
        assert "still filling in functions" in text and "the top folder, drivers, net" in text
        assert "short of memory" not in text
    stopped = _format_overview({"project": "p", "coverage": {**coverage, "fill_stopped": "memory"}})
    assert "paused, because this computer is short of memory" in stopped


def test_answers_say_nothing_of_folders_once_all_are_filled() -> None:
    coverage = _coverage(function_folders=["lib"], filled_folders=["."], folders_without_functions=[])
    (line,) = _gap_lines({"coverage": coverage, "affected_tests": []})
    assert "a symbol cap was reached" in line
    assert "functions:" not in _format_overview({"project": "p", "coverage": coverage})


# -- queries into a part that is not filled in ----------------------------------------------


@pytest.mark.parametrize(("asked", "piece", "expected"), [
    (["drivers/net/a.c"], 20, ["drivers/net", "lib"]),
    (["drivers/net/a.c"], 10, ["drivers/net/a.c", "lib"]),  # its folder would take too long
    (["main.c"], 20, ["lib", "main.c"]),  # never the whole project for a file at the top
    (["drivers/top.c", "drivers/usb/u.c"], 10, ["drivers/top.c", "drivers/usb", "lib"]),
    (["drivers/"], 10, ["drivers/gpu", "lib"]),  # a large folder in parts
    (["kernel/fork.c", "drivers/gpu/x.c", "main.c"], 12, ["kernel", "lib", "main.c"]),  # what still fits
    (["drivers/"], 100, ["drivers", "lib"]),
    (["lib/util.c", "gone.c", "nowhere/"], 10, ["lib"]),
])
def test_what_a_query_asked_for_is_filled_in_first(asked: list[str], piece: int, expected: list[str]) -> None:
    assert folders_asked_for(SIZES, ["lib"], asked, piece) == expected


def _fill(happens: str = "next", **more: Any) -> dict[str, Any]:
    return {"fill": {"asked": [], "users": [], "left": ["drivers", "net"], "happens": happens, "users_happens": happens, **more}}


@pytest.mark.parametrize(("happens", "then"), [
    ("next", "fills this in next"), ("paused", "enough free memory"), ("off", "function_folders"),
    ("uploaded", "from another computer"),
])
def test_an_answer_without_functions_says_what_happens_now(happens: str, then: str) -> None:
    empty = {"symbols": [], "truncated": True, "path": "net/a.c", **_fill(happens, asked=["net/a.c"])}
    for answer in (_format_symbols(empty, "net/a.c", "p"), _format_context(empty)):
        assert "NOT INDEXED YET: the functions of net/a.c." in answer and then in answer
        assert "not evidence that there are no functions" in answer


def test_a_blast_radius_says_whose_calls_it_cannot_show() -> None:
    coverage = _coverage(filled_folders=["lib"], folders_without_functions=["drivers", "net"])
    data = {"coverage": coverage, "affected_tests": []}
    of_the_file = _gap_lines(data | _fill(asked=["net/a.c"], users=["drivers/x.c", "drivers/y.c"]))
    assert "no callers" in of_the_file[0]
    assert "2 directly affected files in drivers, so" in of_the_file[1]
    assert sum("fills this in next" in line for line in of_the_file) == 1
    of_its_users = _gap_lines(data | _fill(users=["drivers/x.c"]))
    assert "fills this in next" in of_its_users[0]
    of_many = _gap_lines(data | _fill(asked=["net/a.c"], users=["drivers/x.c"] * 21, users_happens="later"))
    assert "once Menhir has filled in the whole project" in of_many[1]


def test_a_name_that_is_no_file_may_be_a_function_that_is_missing() -> None:
    assert "drivers, net" in _name_may_be_left_out(_fill())
    assert _name_may_be_left_out({"symbols": []}) == ""
