"""How a large scan is cut into steps. What a step stores is tested on both graph databases in
``tests/infrastructure/test_structure_folder_save_online.py``."""

from __future__ import annotations

from typing import Any

from menhir.infrastructure import structure_publication
from menhir.infrastructure.project_scanner import CallEdge, FileEntry, ProjectScanResult, SymbolEntry
from menhir.infrastructure.structure_publication import STEP_COST_KB, plan_folder_saves, save_steps
from menhir.infrastructure.structure_queries import StructureGraphWriter


class _EmptyStore:
    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return []


def _scan(folders: int, files: int, symbols: int) -> ProjectScanResult:
    paths = [f"pkg{f}/m{i}.py" for f in range(folders) for i in range(files)]
    return ProjectScanResult(
        name="p", root_path="/p", stack="python", description="", project_id="id",
        files=[FileEntry(path, file_mtime=1.0) for path in paths],
        symbols=[SymbolEntry(path, f"f{n}", "function", n, "", "", "") for path in paths for n in range(symbols)],
        call_edges=[CallEdge(f"{path}::f0", f"{paths[-1]}::f0") for path in paths],
    )


def test_a_small_project_is_saved_whole() -> None:
    assert plan_folder_saves(StructureGraphWriter(_EmptyStore()), _scan(3, 3, 10), "s", "u") is None


def test_every_step_fits_the_budget_and_only_the_last_is_final() -> None:
    steps = plan_folder_saves(StructureGraphWriter(_EmptyStore()), _scan(30, 5, 60), "s", "u")
    assert steps is not None and len(steps) > 3
    assert all(sum(op.cost for op in step.ops) <= STEP_COST_KB for step in steps)
    assert [step.final for step in steps] == [False] * (len(steps) - 1) + [True]
    assert sum(op.done for step in steps for op in step.ops) == 30
    assert steps[-1].pending == 0
    assert sorted((step.pending for step in steps), reverse=True) == [step.pending for step in steps]


def test_a_folder_too_big_for_one_step_is_done_with_its_last() -> None:
    steps = plan_folder_saves(StructureGraphWriter(_EmptyStore()), _scan(1, 60, 100), "s", "u")
    assert steps is not None
    done = [sum(op.done for op in step.ops) for step in steps]
    assert len(steps) > 2 and done[-1] == 1 and not any(done[:-1])


def test_a_long_save_renews_its_writer_slot(monkeypatch) -> None:
    steps = plan_folder_saves(StructureGraphWriter(_EmptyStore()), _scan(30, 5, 60), "s", "u")
    assert steps is not None
    clock = iter(range(0, 10_000, 40))
    monkeypatch.setattr(structure_publication.time, "monotonic", lambda: next(clock))
    events: list[str] = []

    def publish(step: Any) -> dict[str, int]:
        events.append("save")
        return {"entities": 1, "edges": 2}

    saved = save_steps(steps, publish, lambda: events.append("renew"))
    assert saved == {"entities": len(steps), "edges": 2 * len(steps)}
    assert events[0] == events[-1] == "save" and "renew" in events


def test_a_first_save_looks_for_no_old_import_links(monkeypatch) -> None:
    """That lookup sends the path of every file with each step, minutes per folder at 78,040 files."""
    looked: list[Any] = []
    monkeypatch.setattr(StructureGraphWriter, "delete_links_not_in", lambda *args, **more: looked.append(more))
    writer = StructureGraphWriter(_EmptyStore())
    steps = plan_folder_saves(writer, _scan(30, 5, 60), "s", "u")
    assert steps is not None
    for step in steps:
        for op in step.ops:
            op.apply(writer)
    assert looked == []
