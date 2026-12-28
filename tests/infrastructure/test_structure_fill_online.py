"""The background fill of a large project, from the first scan to every folder, on both graph databases.

The rule under test: however the fill is cut short, the project ends up as if every folder had been
chosen from the start, and nothing else that scans the project fails or waits for it.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.core.backend_runtime_data_ops_ingest import _INGEST_WRITE_TASKS
from menhir.core.request_context import bind_request_tier, reset_request_tier
from menhir.infrastructure import project_scanner, structure_publication
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.scan_memory import memory_of
from menhir.infrastructure.structure_publication import SaveStep
from menhir.infrastructure.structure_write_fence import IdentityClaim
from menhir.mcp.tools.recall.query_structure import _format_blast_radius
from menhir.services import structure_fill
from menhir.services.scheduler_tasks import refresh_structure_graphs
from menhir.services.structure_fill import fill_large_projects

pytestmark = [pytest.mark.online]

_FOLDERS = ("app", "core", "drivers/gpu", "drivers/net", "drivers/usb", "lib")


class _Checkout:
    """A project on disk whose functions call each other across folders, indexed the way a user does."""

    def __init__(self, repo: Any, adapter: MemoryGraphAdapter, root: Path) -> None:
        self.repo, self.adapter, self.root, self.name = repo, adapter, root, root.name
        for i, folder in enumerate(_FOLDERS):
            (root / folder).mkdir(parents=True)
            after = _FOLDERS[(i + 1) % len(_FOLDERS)].replace("/", ".")
            for n in range(2):
                (root / folder / f"m{n}.py").write_text(
                    f"from {after}.m{n} import run{n} as next{n}\n\ndef run{n}():\n    helper{n}()\n    next{n}()\n\ndef helper{n}(): ...\n"
                )
        self.provider = RuntimeProvider(SimpleNamespace(graph_adapter=adapter), process_session=None)
        self.project_id = self.ingest(identity_action="new")["project_id"]

    def ingest(self, **more: Any) -> dict[str, Any]:
        async def scan_and_save() -> dict[str, Any]:
            result = await self.provider.scan_and_write_project(
                str(self.root), name=None, force=False, session_id="s", user_id="u", **more
            )
            await asyncio.gather(*_INGEST_WRITE_TASKS)
            return result

        token = bind_request_tier("operator")
        try:
            return asyncio.run(scan_and_save())
        finally:
            reset_request_tier(token)

    def fill(self, **more: Any) -> str:
        """The status that one run of the job reports, or "" when there was nothing to do."""
        found = asyncio.run(fill_large_projects(self.adapter, **more))
        return next((d["status"] for d in found.get("details", ()) if d["project"] == self.name), "")

    def coverage(self) -> dict[str, Any]:
        return self.adapter.backend.structure_reads().get_project_coverage(self.name)

    def functions(self) -> set[str]:
        rows = self.repo.execute(
            "MATCH (n:Entity {structure_project: $name, structure_role: 'symbol'}) RETURN n.structure_path AS path",
            {"name": self.name},
        )
        return {row["path"] for row in rows}

    def calls(self) -> int:
        return self.repo.execute(
            "MATCH (a:Entity {structure_project: $name, structure_role: 'symbol'})-[r:CALLS]->() RETURN count(r) AS n",
            {"name": self.name},
        )[0]["n"]

    def drop(self) -> None:
        self.repo.execute("MATCH (n:Entity {structure_project: $name}) DETACH DELETE n", {"name": self.name})
        self.repo.execute("MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p", {"id": self.project_id})


@pytest.fixture(params=["neo4j", "falkor"])
def index(request, tmp_path, monkeypatch) -> Iterator[Callable[[], _Checkout]]:
    if request.param == "falkor":
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo: Any = FalkorLiteRepository(tmp_path / "project.rdb")
    else:
        uri = os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688")
        assert urlparse(uri).hostname in {"127.0.0.1", "localhost", "neo4j", "neo4j2", "neo4j3"}, uri
        repo = Neo4jRepository(
            uri=uri, database="neo4j", user="neo4j",
            password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        )
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(project_scanner, "_MAX_SYMBOLS", 5)  # room for one folder of the project
    monkeypatch.setattr(structure_fill, "PIECE_BYTES", 250)  # and for one in a piece
    monkeypatch.setattr(structure_fill, "QUIET_S", 0.0)
    adapter = MemoryGraphAdapter(repo)
    made: list[_Checkout] = []

    def make() -> _Checkout:
        made.append(_Checkout(repo, adapter, tmp_path / f"fill-{uuid.uuid4().hex[:12]}"))
        return made[-1]

    try:
        yield make
    finally:
        for project in made:
            project.drop()
        repo.close()


def _all_functions() -> set[str]:
    return {f"{folder}/m{n}.py::{name}{n}" for folder in _FOLDERS for n in range(2) for name in ("run", "helper")}


def test_every_folder_is_filled_a_piece_at_a_time(index) -> None:
    project = index()
    seen = [project.functions()]
    assert 0 < len(seen[0]) < 6
    while project.fill() == "filled":
        seen.append(project.functions())
        assert seen[-2] <= seen[-1]
        coverage = project.coverage()
        assert not coverage["partial_index"]
        assert bool(coverage["folders_without_functions"]) == (seen[-1] != _all_functions())
    assert 3 < len(seen) < 9
    assert seen[-1] == _all_functions()
    assert project.calls() == 24
    assert project.fill() == "" and project.ingest()["skipped"]

    whole = index()
    whole.ingest(function_folders=["."])
    assert (whole.functions(), whole.calls()) == (project.functions(), project.calls())


def test_only_the_summary_a_scan_was_to_save_comes_back_when_it_is_skipped(index) -> None:
    """#1810: background writes keep the record of it, and other text may be text you erased."""
    project = index()
    first = project.ingest()
    assert first["skipped"] and first["narrative"].startswith("Project ")
    assert project.fill() == "filled"
    assert project.ingest()["narrative"] == first["narrative"]
    assert project.ingest(narrative_namespace="other")["narrative"] == ""

    project.repo.execute(
        "MATCH (p:Entity {structure_project: $name, structure_role: 'project'}) SET p.scan_narrative_marker = null",
        {"name": project.name},
    )
    older = project.ingest()  # scanned before the marker existed
    assert older["skipped"] and older["narrative"] == ""


def test_chosen_folders_stay_and_new_code_is_filled_too(index) -> None:
    project = index()
    project.ingest(function_folders=["lib"])
    assert {path.split("/")[0] for path in project.functions()} == {"lib"}
    assert project.fill() == "filled"
    first = project.adapter.get_scan_folders(project.project_id)
    assert first["function_folders"] == ["lib"] and len(first["filled_folders"]) == 2
    project.ingest(function_folders=["core"])  # another choice takes back nothing
    assert {"lib", "core"} <= {path.split("/")[0] for path in project.functions()}
    (project.root / "app" / "new.py").write_text("def added(): ...\n")
    asyncio.run(refresh_structure_graphs(project.adapter))
    while project.fill() == "filled":
        pass
    assert project.functions() == _all_functions() | {"app/new.py::added"}


def test_with_the_fill_switched_off_a_choice_is_all_that_is_kept(index, monkeypatch) -> None:
    project = index()
    assert project.fill() == "filled"
    monkeypatch.setenv("MENHIR_STRUCTURE_FILL_ENABLED", "false")
    project.ingest(function_folders=["core"])
    assert {path.split("/")[0] for path in project.functions()} == {"core"}


def test_a_project_that_fits_is_left_alone(index, monkeypatch) -> None:
    monkeypatch.setattr(project_scanner, "_MAX_SYMBOLS", 100)
    project = index()
    before = project.repo.execute("MATCH (n:Entity {structure_project: $n}) RETURN properties(n) AS p", {"n": project.name})
    assert project.fill() == ""
    assert before == project.repo.execute(
        "MATCH (n:Entity {structure_project: $n}) RETURN properties(n) AS p", {"n": project.name}
    )


def test_a_project_saved_by_an_earlier_version_is_counted_first(index) -> None:
    project = index()
    project.repo.execute(
        "MATCH (n:Entity {structure_project: $n, structure_role: 'project'}) SET n.folders_without_functions = null",
        {"n": project.name},
    )
    before = project.functions()
    assert project.fill() == "counted" and project.functions() == before
    assert project.fill() == "filled"


def test_a_stopped_save_is_finished_and_the_fill_goes_on(index, monkeypatch) -> None:
    """As after a restart: what is known of earlier runs is gone too."""
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", 40)
    project = index()
    with monkeypatch.context() as patch:
        apply, left = SaveStep.apply, [1]

        def failing(self: SaveStep, writer: Any) -> dict[str, int]:
            if not left[0]:
                raise ConnectionError("the server was stopped")
            left[0] -= 1
            return apply(self, writer)

        patch.setattr(SaveStep, "apply", failing)
        assert project.fill() == "error"
    assert project.coverage()["partial_index"]
    structure_fill._seen.clear()
    filled = project.adapter.get_scan_folders(project.project_id)["filled_folders"]
    assert filled
    asyncio.run(refresh_structure_graphs(project.adapter))
    assert not project.coverage()["partial_index"]
    assert project.adapter.get_scan_folders(project.project_id)["filled_folders"] == filled
    while project.fill() == "filled":
        pass
    assert project.functions() == _all_functions()


def test_it_waits_for_memory_and_says_so(index, monkeypatch) -> None:
    project = index()
    before = project.functions()
    with monkeypatch.context() as patch:
        patch.setattr(structure_fill, "free_memory", lambda: structure_fill.MEMORY_RESERVE + 1000)
        assert project.fill() == "memory"
    assert project.coverage()["fill_stopped"] == "memory"
    assert project.functions() == before
    assert project.fill() == "memory"  # not looked at again at once
    monkeypatch.setattr(structure_fill, "MEMORY_RETRY_S", 0)
    assert project.fill() == "filled"
    assert project.coverage()["fill_stopped"] == ""


def test_it_steps_aside_for_another_scan(index, monkeypatch) -> None:
    project = index()
    with memory_of(project.root):  # one that is reading the files
        assert project.fill() == "other_scan"

    monkeypatch.setattr(structure_fill, "_LOOK_EVERY_S", 0.0)
    looks: list[int] = []

    def begins_in_the_middle(self: structure_fill._Guard, needed: int) -> None:
        looks.append(needed)
        if len(looks) == 8:
            claim, _ = structure_fill_claim(project)
            project.adapter.begin_structure_scan(claim)

    with monkeypatch.context() as patch:
        patch.setattr(structure_fill._Guard, "leave_memory", begins_in_the_middle)
        assert project.fill() == "other_scan"
    assert len(looks) == 8
    monkeypatch.setattr(structure_fill, "QUIET_S", 60.0)
    assert project.fill() == "other_scan"  # that scan may not have been saved yet
    monkeypatch.setattr(structure_fill, "QUIET_S", 0.0)
    assert project.fill() == "filled"
    monkeypatch.setattr(structure_fill, "QUIET_S", 60.0)
    assert project.fill() == "filled"  # after a run of its own there is nothing to wait for


def structure_fill_claim(project: _Checkout) -> tuple[IdentityClaim | None, dict[str, str]]:
    from menhir.services.scheduler_tasks_structure import claim_for_background_scan

    return claim_for_background_scan(project.adapter, project.name, str(project.root))


def test_a_stopping_server_waits_neither_for_a_scan_nor_for_a_save(index, monkeypatch) -> None:
    project = index()
    assert project.fill(should_stop=lambda: True) == "stopping"
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", 40)
    apply, steps = SaveStep.apply, []

    def counted(self: SaveStep, writer: Any) -> dict[str, int]:
        steps.append(self)
        return apply(self, writer)

    monkeypatch.setattr(SaveStep, "apply", counted)
    assert project.fill(should_stop=lambda: bool(steps)) == "stopping"
    assert len(steps) == 1
    while project.fill() == "filled":  # the first of these finishes the save too
        pass
    assert project.functions() == _all_functions() and not project.coverage()["partial_index"]


# -- queries into a part that is not filled in ----------------------------------------------


def _asked(project: _Checkout, query_type: str, **params: Any) -> dict[str, Any]:
    return asyncio.run(project.provider.query_structure(project.name, query_type, params))


@pytest.mark.parametrize("chosen", [None, ["lib"]])
def test_what_a_query_asks_for_is_filled_in_next(index, chosen) -> None:
    project = index()
    project.ingest(**({"function_folders": chosen} if chosen else {}))
    path = "drivers/usb/m1.py"  # by name nearly the last one
    for query_type in ("symbols", "context"):
        empty = _asked(project, query_type, path=path)
        assert empty["symbols"] == [] and empty["fill"]["asked"] == [path]
        assert empty["fill"]["happens"] == "next"
    assert project.fill() == "filled"
    for query_type in ("symbols", "context"):
        found = _asked(project, query_type, path=path)
        assert {s["name"] for s in found["symbols"]} == {"run1", "helper1"}
        assert found["fill"]["asked"] == []
    project.fill()
    while project.fill() == "filled":
        pass
    assert "fill" not in _asked(project, "symbols", path=path)


def test_callers_in_folders_without_functions_are_filled_in_next(index) -> None:
    project = index()
    project.ingest(function_folders=["core"])
    before = _asked(project, "blast_radius", file_paths=["core/m0.py"])
    assert before["function_callers"] == [] and before["directly_affected"] == ["app/m0.py"]
    assert before["fill"]["asked"] == [] and before["fill"]["users"] == ["app/m0.py"]
    text = _format_blast_radius(before, project.name)
    assert "1 directly affected file in app, so calls from there are missing" in text
    assert "still filling in functions" in text and "Functions are kept only for" not in text
    assert "No caller found (uses of the name): run0" in text
    assert project.fill() == "filled"
    after = _asked(project, "blast_radius", file_paths=["core/m0.py"])
    assert [c["caller_file"] for c in after["function_callers"]] == ["app/m0.py"]
    assert after["fill"]["users"] == []


def test_a_folder_is_not_ready_before_it_is_saved(index, monkeypatch) -> None:
    """The first step of a save already lists the folder as filled."""
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", 40)
    project = index()
    path = "drivers/usb/m0.py"
    assert _asked(project, "symbols", path=path)["fill"]["asked"] == [path]
    apply, seen = SaveStep.apply, []

    def between(self: SaveStep, writer: Any) -> dict[str, int]:
        seen.extend(_asked(project, "symbols", path=asked) for asked in (path, "drivers/usb/") if self.pending)
        return apply(self, writer)

    with monkeypatch.context() as patch:
        patch.setattr(SaveStep, "apply", between)
        assert project.fill() == "filled"
    assert seen and all(answer["symbols"] or answer["fill"]["asked"] for answer in seen)
    assert _asked(project, "symbols", path="drivers/usb/")["fill"]["asked"] == []


def test_a_file_used_everywhere_does_not_push_out_what_was_asked(index, monkeypatch) -> None:
    monkeypatch.setattr(structure_fill, "_USERS_KEPT", 0)
    project = index()
    project.ingest(function_folders=["core"])
    _asked(project, "symbols", path="lib/m0.py")
    wide = _asked(project, "blast_radius", file_paths=["drivers/usb/m0.py"])["fill"]
    assert (wide["asked"], wide["users"]) == (["drivers/usb/m0.py"], ["drivers/net/m0.py"])
    assert (wide["happens"], wide["users_happens"]) == ("next", "later")
    assert project.adapter.get_fill_state(project.name)["fill_first"] == ["drivers/usb/m0.py", "lib/m0.py"]


def test_a_query_says_when_nothing_will_be_filled_in(index, monkeypatch) -> None:
    project = index()
    project.ingest(function_folders=["core"])
    with monkeypatch.context() as patch:
        patch.setattr(structure_fill, "free_memory", lambda: 0)
        assert project.fill() == "memory"
    assert _asked(project, "symbols", path="lib/m0.py")["fill"]["happens"] == "paused"
    monkeypatch.setenv("MENHIR_STRUCTURE_FILL_ENABLED", "false")
    assert _asked(project, "symbols", path="app/m0.py")["fill"]["happens"] == "off"
    assert project.adapter.get_fill_state(project.name)["fill_first"] == ["lib/m0.py"]


def test_an_uploaded_project_is_never_promised_more(index) -> None:
    project = index()
    host = "MATCH (p:ProjectIdentity {project_id: $id}) SET p.bound_host = $host"
    project.repo.execute(host, {"id": project.project_id, "host": "remote:laptop"})
    assert _asked(project, "symbols", path="lib/m0.py")["fill"]["happens"] == "uploaded"
    assert project.adapter.get_fill_state(project.name)["fill_first"] == [] and project.fill() == ""


def test_a_query_never_fails_for_what_it_adds(index, monkeypatch) -> None:
    project = index()

    def broken(*_: Any) -> dict[str, Any]:
        raise ConnectionError

    monkeypatch.setattr(project.adapter, "get_fill_state", broken)
    assert "fill" not in _asked(project, "symbols", path="lib/m0.py")
