"""Fills in the functions of a large project, some folders at a time, in the background.

A scan keeps the functions of the folders someone chose, or as many as the symbol cap allows. This job
adds the other folders: first those edited last, then those that other code uses most. Each run adds one
piece to one project, and stores with it which folders are filled, so a restart goes on from there.

It gives way to every other scan of the project, and it stops while the computer is short of memory.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from menhir.config import MemorySettings
from menhir.infrastructure.free_memory import free_memory
from menhir.infrastructure.git_binding import run_git
from menhir.infrastructure.graph_backend import SagaOwnershipRevoked, revocation_scope
from menhir.infrastructure.project_identity_binding import REMOTE_HOST_PREFIX, binding_host
from menhir.infrastructure.project_scanner_symbols import clean_function_folders, lies_in_any
from menhir.infrastructure.scan_memory import ScanStopped, memory_of
from menhir.infrastructure.structure_write_fence import (
    STALE_WRITER_SECONDS,
    WRITE_AUTH_SYSTEM,
    IdentityClaim,
    StaleStructureScan,
    StructureWritesFrozen,
    WriteAttribution,
)
from menhir.services.scheduler_protocols import SchedulerGraphAdapter

logger = logging.getLogger(__name__)

#: Source text added by one run. More means fewer runs, each of which looks at every file of the project
#: again. Less means that other jobs and scans wait less for the current run.
PIECE_BYTES = 32 * 1024 * 1024
#: The same for a run that serves queries, which should be ready soon.
ASKED_BYTES = 8 * 1024 * 1024

#: A scan started by something else gets this long without another run in between.
QUIET_S = 60.0
#: After a stop for memory, the next look at whether there is enough.
MEMORY_RETRY_S = 900
#: What the computer keeps free for everything else while a run goes on.
MEMORY_RESERVE = 512 * 1024 * 1024
#: What a scan takes at its peak, measured on Linux 6.8: for each file, and for each byte of source in
#: the folders that keep their functions.
_BYTES_PER_FILE = 12 * 1024
_BYTES_PER_SOURCE_BYTE = 1.0
_LOOK_EVERY_S = 1.0

_ATTRIBUTION = WriteAttribution(by="system", source="system:fill", auth=WRITE_AUTH_SYSTEM)

_SHORT_OF_MEMORY = "memory"
_OTHER_SCAN = "other_scan"
_STOPPING = "stopping"

#: Per project: the newest scan number seen, when it was first seen, and whether it was a run's own.
_seen: dict[str, tuple[int, float, bool]] = {}


async def fill_large_projects(
    graph_adapter: SchedulerGraphAdapter, *, should_stop: Callable[[], bool] = lambda: False
) -> dict[str, object]:
    """Add the next folders to the first project that can take some."""
    return await asyncio.to_thread(_fill_first, graph_adapter, should_stop)


def _fill_first(graph: SchedulerGraphAdapter, should_stop: Callable[[], bool]) -> dict[str, object]:
    from menhir.services.remote_projects import RemoteProjectsUnknown, remote_project_names

    projects = graph.list_projects_to_fill()
    details: list[dict[str, object]] = []
    if projects:
        try:
            remote = remote_project_names(graph)
        except RemoteProjectsUnknown as error:
            logger.warning("Folder fill did nothing: %s", error)
            return {"projects": len(projects), "filled": 0, "details": [{"status": "remote_check_unavailable"}]}
        for project in projects:
            host = project["bound_host"].casefold()
            if project["name"] in remote or host not in ("", binding_host().casefold()):
                continue  # the files are on another computer
            if not os.path.isdir(project["root_path"] or ""):
                continue
            try:
                status, more = _fill_project(graph, project, should_stop)
            except Exception as error:  # noqa: BLE001 - one project must not stop the others
                logger.warning("Folder fill failed for %s: %s", project["name"], error)
                status, more = "error", {"error": str(error)}
            details.append({"project": project["name"], "status": status, **more})
            if status in ("filled", "counted") or should_stop():
                break
    return {
        "projects": len(projects), "filled": sum(d["status"] == "filled" for d in details), "details": details,
    }


def _fill_project(
    graph: SchedulerGraphAdapter, project: Mapping[str, Any], should_stop: Callable[[], bool]
) -> tuple[str, dict[str, object]]:
    project_id = project["project_id"]
    claim, in_the_way = _may_run(graph, project)
    if claim is None:
        return in_the_way, {}
    try:
        status, more = _scan_and_save(graph, project, claim, _Guard(graph, claim, should_stop))
    except ScanStopped as stop:
        if str(stop) == _SHORT_OF_MEMORY:
            logger.warning("Folder fill of %s stopped: this computer is short of memory", project["name"])
            graph.note_fill(project_id, {"fill_stopped": _SHORT_OF_MEMORY, "fill_stopped_at": int(time.time())})
        return str(stop), {}
    except SagaOwnershipRevoked:
        return _STOPPING, {}
    except StaleStructureScan:
        return _OTHER_SCAN, {}
    except StructureWritesFrozen:
        return "frozen_for_migration", {}
    if project["stopped_at"]:
        graph.note_fill(project_id, {"fill_stopped": None, "fill_stopped_at": None})
    return status, more


def _may_run(graph: SchedulerGraphAdapter, project: Mapping[str, Any]) -> tuple[IdentityClaim | None, str]:
    """The identity to write under, or None and what is in the way."""
    from menhir.services.scheduler_tasks_structure import claim_for_background_scan

    project_id = project["project_id"]
    if time.time() - (project["stopped_at"] or 0) < MEMORY_RETRY_S:
        return None, _SHORT_OF_MEMORY
    if not _is_quiet(project_id, int(project["scan_generation"] or 0)):
        return None, _OTHER_SCAN
    claim, refused = claim_for_background_scan(graph, project["name"], project["root_path"])
    if claim is None:
        return None, refused["status"]
    if claim.project_id != project_id:
        return None, "other_identity"
    if any(writer["age_s"] <= STALE_WRITER_SECONDS for writer in graph.describe_active_writers(project_id)):
        return None, "save_in_progress"
    return claim, ""


def _scan_and_save(
    graph: SchedulerGraphAdapter, project: Mapping[str, Any], claim: IdentityClaim, guard: _Guard
) -> tuple[str, dict[str, object]]:
    from menhir.infrastructure.project_scanner import ProjectScanner

    root = project["root_path"]
    guard.leave_memory(0)
    with memory_of(root, wait_s=0, stop=guard) as memory:
        if not memory.active:  # another scan of the project is reading, or there is no place to remember
            return _OTHER_SCAN, {}
        guard.begin()
        scan = ProjectScanner().scan(
            root, project["name"], memory=memory, **graph.get_scan_folders(claim.project_id),
            fill=_plan(root, project["fill_first"] or [], guard) if project["counted"] else None,
        )
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.scan_generation = guard.generation
    if scan.scan_fingerprint == project["scan_fingerprint"]:
        graph.note_fill(claim.project_id, {"folders_without_functions": scan.folders_without_functions})
        return "counted", {}
    guard(at_once=True)
    with revocation_scope(_go_on(guard.should_stop)):
        saved = graph.write_project_structure(scan, "fill", "system", attribution=_ATTRIBUTION)
    left = len(scan.folders_without_functions or ())
    return "filled", {"functions": len(scan.symbols), "folders_left": left, **saved}


def _go_on(should_stop: Callable[[], bool]) -> Callable[[], bool]:
    """Whether a save may go on. It is refused once: what the save does to end cleanly must go through."""
    refused = False

    def go_on() -> bool:
        nonlocal refused
        refused_before, refused = refused, refused or should_stop()
        return refused_before or not refused

    return go_on


def _is_quiet(project_id: str, generation: int) -> bool:
    """Whether the newest scan of the project is a run's own, or has had its time.

    Another scan may be between reading the files and saving them, where nothing shows that it is under
    way. A run that began there would make its save fail.
    """
    known = _seen.get(project_id)
    if known is None or known[0] != generation:
        known = _seen[project_id] = (generation, time.monotonic(), False)
    return known[2] or time.monotonic() - known[1] >= QUIET_S


class _Guard:
    """Ends a run by raising `ScanStopped`: for a newer scan, for memory, or because the server stops."""

    def __init__(self, graph: SchedulerGraphAdapter, claim: IdentityClaim, should_stop: Callable[[], bool]) -> None:
        self._graph = graph
        self._claim = claim
        self.should_stop = should_stop
        self._looked = 0.0
        self.generation = 0

    def begin(self) -> None:
        self.generation = self._graph.begin_structure_scan(self._claim)
        _seen[self._claim.project_id] = (self.generation, time.monotonic(), True)

    def __call__(self, *, at_once: bool = False) -> None:
        now = time.monotonic()
        if now - self._looked < _LOOK_EVERY_S and not at_once:
            return
        self._looked = now
        if self.should_stop():
            raise ScanStopped(_STOPPING)
        if self.generation and self._graph.get_scan_generation(self._claim.project_id) != self.generation:
            raise ScanStopped(_OTHER_SCAN)
        self.leave_memory(0)

    @staticmethod
    def leave_memory(needed: int) -> None:
        """Stop unless *needed* bytes can be taken and the reserve stays."""
        free = free_memory()
        if free is not None and free < needed + MEMORY_RESERVE:
            raise ScanStopped(_SHORT_OF_MEMORY)


def _plan(
    root: str, asked: Sequence[str], guard: _Guard
) -> Callable[[Mapping[str, int], list[str], list[str], Mapping[str, int]], list[str]]:
    def fill(
        sizes: Mapping[str, int], chosen: list[str], filled: list[str], users: Mapping[str, int]
    ) -> list[str]:
        done = [*chosen, *filled]
        folders = folders_asked_for(sizes, done, asked, ASKED_BYTES)
        if folders == clean_function_folders(done):
            folders = next_folders(sizes, done, recently_edited(root), users, PIECE_BYTES)
        kept = set(folders)
        source = sum(size for path, size in sizes.items() if lies_in_any(path, kept))
        guard.leave_memory(int(len(sizes) * _BYTES_PER_FILE + source * _BYTES_PER_SOURCE_BYTE))
        return folders

    return fill


def recently_edited(root: str) -> list[str]:
    """Files of the project that were edited lately, the last one first, as far as Git knows."""
    found: dict[str, None] = {}
    for args in (
        ("diff", "--name-only", "--no-ext-diff", "--relative", "-z", "HEAD"),
        ("log", "--name-only", "--no-renames", "--no-ext-diff", "--relative", "-z", "--format=", "-n", "50"),
    ):
        done = run_git(Path(root), *args)
        if done is not None and done.returncode == 0:
            found.update(dict.fromkeys(filter(None, done.stdout.decode("utf-8", "replace").split("\0"))))
    return list(found)


class _Missing:
    """How many bytes of the files in *sizes* lie outside the *done* folders, for each file and folder."""

    def __init__(self, sizes: Mapping[str, int], done: Collection[str]) -> None:
        self.files = [path for path in sizes if not lies_in_any(path, done)]
        self.total: dict[str, int] = defaultdict(int)
        self._inside: dict[str, set[str]] = defaultdict(set)
        for path in self.files:
            self.total[path] = sizes[path]
            child = ""
            for folder in _folders_of(path):
                self.total[folder] += sizes[path]
                if child:
                    self._inside[folder].add(child)
                child = folder

    def units(self, folder: str, piece: int) -> list[str]:
        """*folder* if it is no larger than *piece*, or else its subfolders, cut up the same way.

        Once no subfolder is missing, the folder itself stands for the files directly in it.
        """
        if self.total[folder] <= piece or not self._inside[folder]:
            return [folder]
        return [unit for child in sorted(self._inside[folder]) for unit in self.units(child, piece)]


def folders_asked_for(
    sizes: Mapping[str, int], done: Collection[str], asked: Sequence[str], piece: int
) -> list[str]:
    """The *done* folders and those of the *asked* files and folders, the first ones first, up to *piece* bytes.

    A file comes with its folder where that is small enough, since the next question is likely to be there.
    """
    done = set(done)
    missing = _Missing(sizes, done)
    files, added = set(missing.files), 0
    for path in (asked_for.rstrip("/") for asked_for in asked):
        folder = _folders_of(path)[0]
        if path in files:
            units = [folder if folder != "." and missing.total[folder] <= piece else path]
        else:
            units = missing.units(path, piece) if path in missing.total else []
        for unit in units:
            if lies_in_any(unit, done) or (added and added + missing.total[unit] > piece):
                continue
            done.add(unit)
            added += missing.total[unit]
    return clean_function_folders(done)


def next_folders(
    sizes: Mapping[str, int], done: Collection[str], recent: Sequence[str], users: Mapping[str, int], piece: int
) -> list[str]:
    """The *done* folders and the ones to add next: about *piece* bytes of the files in *sizes*.

    First those with *recent* edits, then those with the most *users* for their size. When a function comes
    in, the calls of every file that uses it are worked out again, so what is used everywhere costs least
    while few files are filled in.

    A folder larger than a piece is added one subfolder at a time, and as a whole once nothing else in it
    is missing. A folder that lies in another one is not listed.
    """
    done = set(done)
    missing = _Missing(sizes, done)
    place = {path: i for i, path in enumerate(recent)}
    last = len(place)
    edited: dict[str, int] = defaultdict(lambda: last)
    used: dict[str, int] = defaultdict(int)
    for path in missing.files:
        for folder in _folders_of(path):
            edited[folder] = min(edited[folder], place.get(path, last))
            used[folder] += users.get(path, 0)

    def rank(folder: str) -> tuple[int, float, str]:
        return edited[folder], -used[folder] / max(missing.total[folder], 1), folder

    added = 0
    units = missing.units(".", piece) if missing.files else []
    for unit in sorted(units, key=rank):
        size = missing.total[unit]
        if added and added + size > piece:
            break
        added += size
        done.add(unit)
        for folder in _folders_of(unit):
            missing.total[folder] -= size
            if not missing.total[folder]:  # nothing is missing in it any more, so it stands for its parts
                done.add(folder)
    return clean_function_folders(done)


def _folders_of(path: str) -> list[str]:
    """The folders that *path* lies in, the nearest first, ending with "." for the project."""
    folders = []
    while "/" in path:
        path = path.rpartition("/")[0]
        folders.append(path)
    return [*(folder for folder in folders if folder != "."), "."]


# -- queries into a part that is not filled in ---------------------------------------------------

#: Paths that queries asked for and the fill has not reached, kept per project. The newest come first.
_ASKED_KEPT = 50
#: When more files than this use what a query asked for, only filling in everything brings all their calls.
_USERS_KEPT = 20


def say_what_is_not_filled(
    graph: SchedulerGraphAdapter, project: str, query_type: str, params: Mapping[str, Any], answer: object
) -> None:
    """Add to the *answer* of a structure query which functions it lacks, and have those filled in next.

    ``answer["fill"]`` then holds the asked-for paths without functions, the files that use them and have
    none either, the folders with such files, and what happens now: "next", "paused", "off" or
    "uploaded", for a project from another computer that this server cannot read. For the files that use
    them, when they are too many to go first, that is "later".
    """
    if query_type not in ("symbols", "context", "blast_radius") or not isinstance(answer, dict):
        return
    try:
        state = graph.get_fill_state(project)
        if not state:
            return
        # While a save goes on, folders that it has not reached are on the list already.
        done = set() if state["folders_pending"] else set(state["done"])
        asked, users = _without_functions(graph, project, params, answer, done)
        happens = _what_happens(state)
        will_fill = happens in ("next", "paused")
        many = len(users) > _USERS_KEPT and will_fill
        answer["fill"] = {
            "asked": asked, "users": users, "left": state["left"], "happens": happens,
            "users_happens": "later" if many else happens,
        }
        first = list(dict.fromkeys([*asked, *state["fill_first"], *([] if many else users)]))[:_ASKED_KEPT]
        if will_fill and first != state["fill_first"]:
            graph.note_fill(state["project_id"], {"fill_first": first})
    except Exception as error:  # noqa: BLE001 - the answer itself stands without this
        logger.warning("Could not tell which folders of %s are not filled in: %s", project, error)


def _without_functions(
    graph: SchedulerGraphAdapter, project: str, params: Mapping[str, Any], answer: Mapping[str, Any],
    done: set[str],
) -> tuple[list[str], list[str]]:
    """The asked-for paths whose functions were left out, and the files with none that use those paths."""
    path = str(params.get("path") or "")
    if "changed" not in answer:  # symbols of a file or a folder, or the context of a file
        if path.endswith("/"):
            left_out = answer.get("truncated") and not lies_in_any(path.rstrip("/"), done)
        else:
            left_out = answer.get("truncated") and not answer.get("symbols")
        return ([path] if path and left_out else []), []
    changed, users = list(answer["changed"]), list(answer["directly_affected"])
    missing = set(graph.files_with_functions_left_out(project, [*changed, *users]))
    return [p for p in changed if p in missing], [p for p in users if p in missing]


def _what_happens(state: Mapping[str, Any]) -> str:
    if state["bound_host"].startswith(REMOTE_HOST_PREFIX):
        return "uploaded"
    settings = MemorySettings.from_env()
    here = state["bound_host"].casefold() in ("", binding_host().casefold())
    if not (settings.structure_fill_enabled and settings.structure_watcher_enabled and here):
        return "off"
    return "paused" if state["stopped"] else "next"
