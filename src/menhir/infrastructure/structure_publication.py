"""Save a large scan folder by folder, each group of folders in one transaction.

``write_project`` saves a whole scan in one transaction, and Neo4j holds all of it in memory: about
22 KB per function, more when it replaces an older copy. That suits a small project. A larger one is
split here into steps that each fit ``STEP_COST_KB``, so memory stays flat at any size.

What a reader can rely on:

* **A step is all or nothing**, and every step passes the same identity and scan guard as a whole
  publication. A change that fits one step is one transaction, as before.
* **A folder is done when its digest is stored.** The digest covers every row and link saved for the
  folder. The next scan skips a folder whose digest still matches, which is also how a save that was
  cut short continues.
* **Until the last step the project says so.** ``folders_pending`` counts the folders still to come,
  ``partial_index`` is true, and there is no ``scan_fingerprint``, so no later scan is skipped as
  unchanged.

How links between folders survive: files and functions are updated in place, so a link into them
stays. A call is written with the caller's folder when the callee is stored, and otherwise with the
callee's folder, which then writes the calls of every folder that is already done.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_identity_binding import nested_links_wrong
from menhir.infrastructure.project_scanner import DirEntry, FileEntry, ProjectScanResult, SymbolEntry
from menhir.infrastructure.saga_revocation import raise_if_revoked
from menhir.infrastructure.structure_queries_core import STRUCTURE_SOURCE, logger
from menhir.infrastructure.structure_write_fence import WRITER_RENEW_SECONDS

if TYPE_CHECKING:
    from menhir.infrastructure.project_identity_binding import NestedTarget
    from menhir.infrastructure.structure_queries import StructureGraphWriter

__all__ = ["STEP_COST_KB", "SaveStep", "plan_folder_saves", "save_steps"]

#: Neo4j transaction memory one step may take, in KB: about 2,000 functions with their calls.
STEP_COST_KB = 55_000
#: Measured on Neo4j 5, not re-checked on 2026.11 (`.agent/reference/menhir-code-graph-accuracy-record.md`).
_SYMBOL_KB, _FILE_KB, _LINK_KB = 22, 17, 2

#: Part of every digest. Raise it when the rows saved for an unchanged scan change.
_DIGEST_VERSION = 1

_FILE_ROLES = ("file", "entrypoint", "config", "test")

_Edge = dict[str, str]
_Counts = tuple[int, int]


@dataclass(frozen=True)
class _Op:
    """Some writes that belong in one transaction. *done* is how many folders they complete."""

    cost: int
    apply: Callable[[StructureGraphWriter], _Counts]
    done: int = 0


@dataclass(frozen=True)
class SaveStep:
    """One transaction of a save."""

    scan: ProjectScanResult
    ops: tuple[_Op, ...]
    pending: int
    final: bool

    def apply(self, writer: StructureGraphWriter) -> dict[str, int]:
        entities = edges = 0
        for op in self.ops:
            new_entities, new_edges = op.apply(writer)
            entities += new_entities
            edges += new_edges
        # Last on purpose: FalkorDB checks this statement's count to decide whether the step holds.
        if self.final:
            if not self.scan.partial_index:  # a partial scan does not prove that a path is gone
                writer.collect_removed_files(self.scan.name, self.scan.project_id)
            writer.mark_folders_saved(self.scan)
            writer.complete_project(self.scan)
        else:
            writer.mark_folders_pending(self.scan, self.pending)
        return {"entities": entities, "edges": edges}


@dataclass
class _Folder:
    path: str
    files: list[FileEntry] = field(default_factory=list)
    digest: str = ""


@dataclass(frozen=True)
class _Stored:
    """What the graph holds for the project before the save."""

    file_mtimes: dict[str, float]
    #: Files and scanner-written documents, the paths a scan may delete.
    scanned: set[str]
    directories: dict[str, str]
    digests: dict[str, str]
    project_digest: str
    #: Paths with a row that the save takes over or merges first, so what is stored proves nothing.
    adopted: set[str]
    #: Files with functions left out.
    truncated: set[str]


def plan_folder_saves(
    writer: StructureGraphWriter,
    scan: ProjectScanResult,
    session_id: str,
    user_id: str,
    nested_targets: dict[str, NestedTarget] | None = None,
) -> list[SaveStep] | None:
    """The steps that save *scan*, or None when ``write_project`` should save it in one.

    *writer* only reads here.

    A project saved by folder stays so: only this module keeps the folder digests true.
    """
    if _scan_cost(scan) <= STEP_COST_KB and not writer.saved_by_folder(scan.name):
        return None
    return _Plan(writer, scan, session_id, user_id, nested_targets).steps()


def save_steps(
    steps: list[SaveStep] | None,
    publish: Callable[[SaveStep | None], dict[str, int]],
    renew: Callable[[], None],
) -> dict[str, int]:
    """Publish *steps* in order, or the whole scan (``publish(None)``) when there are none.

    *renew* is called between steps once the writer's slot is getting old. A caller that must stop
    (`revocation_scope`) is stopped between steps too; the next scan continues from there.
    """
    if steps is None:
        return publish(None)
    saved = {"entities": 0, "edges": 0}
    slot_taken = time.monotonic()
    for position, step in enumerate(steps):
        raise_if_revoked("a save by folder was stopped between two steps")
        if position and time.monotonic() - slot_taken > WRITER_RENEW_SECONDS:
            renew()
            slot_taken = time.monotonic()
        counts = publish(step)
        saved = {key: saved[key] + counts[key] for key in saved}
    logger.info(
        "Structure save complete: project=%s steps=%d entities=%d edges=%d",
        steps[-1].scan.name, len(steps), saved["entities"], saved["edges"],
    )
    return saved


def _scan_cost(scan: ProjectScanResult) -> int:
    links = len(scan.call_edges) + len(scan.imports) + len(scan.test_edges)
    return len(scan.symbols) * _SYMBOL_KB + len(scan.files) * _FILE_KB + links * _LINK_KB


def _folder_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else "."


def _file_of(symbol_path: str) -> str:
    return symbol_path.split("::", 1)[0]


def _edge(source: str, target: str) -> _Edge:
    return {"source_path": source, "target_path": target}


def _truncated(rows: list[dict[str, Any]]) -> set[str]:
    return {str(row["path"]) for row in rows if row.get("truncated")}


def _slices(rows: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def _digest(rows: list[object]) -> str:
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


class _Plan:
    """Compares one scan with the graph and lists the writes that are left."""

    def __init__(
        self,
        writer: StructureGraphWriter,
        scan: ProjectScanResult,
        session_id: str,
        user_id: str,
        nested_targets: dict[str, NestedTarget] | None = None,
    ) -> None:
        self.scan = scan
        self.nested_targets = nested_targets
        self.name = scan.name
        self.project_id = scan.project_id
        self.stamps = {
            "structure_project": scan.name, "structure_project_id": scan.project_id,
            "session_id": session_id, "user_id": user_id, "now": datetime.now(UTC).isoformat(),
        }
        self.unread = set(scan.import_sources_unread)
        self.truncated = set(scan.truncated_symbol_files)
        # A call can depend on any file, so one unread or left-out file proves nothing about the
        # calls that were not found again (#908).
        self.prune_calls = not scan.partial_index and not self.unread
        self.paths = [f.rel_path for f in scan.files]

        self.symbols: dict[str, list[SymbolEntry]] = defaultdict(list)
        for symbol in scan.symbols:
            self.symbols[symbol.file_path].append(symbol)
        self.imports = self._by_file(_edge(e.source_path, e.target_path) for e in scan.imports)
        self.tests = self._by_file(_edge(e.test_path, e.source_path) for e in scan.test_edges)
        self.calls = self._by_file(_edge(e.caller_path, e.callee_path) for e in scan.call_edges)

        self.folders = self._folders()
        known = {d.rel_path for d in scan.directories}
        self.directories = [
            *scan.directories, *(DirEntry(p) for p in self.folders if p != "." and p not in known)
        ]
        self.writer = writer
        self.stored = self._read_stored()
        self.changed = [
            f for f in self.folders.values() if not f.digest or self.stored.digests.get(f.path) != f.digest
        ]
        self.relinked = self._only_new_calls()
        self.changed = [f for f in self.changed if f.path not in self.relinked]

    # -- reading ----------------------------------------------------------------------------

    @staticmethod
    def _by_file(edges: Iterable[_Edge]) -> dict[str, list[_Edge]]:
        found: dict[str, list[_Edge]] = defaultdict(list)
        for edge in edges:
            found[_file_of(edge["source_path"])].append(edge)
        return found

    def _folders(self) -> dict[str, _Folder]:
        folders: dict[str, _Folder] = {}
        for entry in sorted(self.scan.files, key=lambda f: (_folder_of(f.rel_path), f.rel_path)):
            path = _folder_of(entry.rel_path)
            folders.setdefault(path, _Folder(path)).files.append(entry)
        for folder in folders.values():
            folder.digest = self._folder_digest(folder)
        return folders

    def _only_new_calls(self) -> dict[str, _Folder]:
        """Folders where nothing changed but calls into files that had no function stored so far.

        Those calls are saved with the functions they lead to (`_calls_into`). Without this, filling in
        one folder of a large project would save again every folder that calls into it.
        """
        truncated = [path for path in self.stored.truncated if self.symbols.get(path)]
        counts = self.writer.stored_symbol_counts(self.name, self.project_id, truncated)
        filled = {path for path in truncated if not counts.get(path)}
        return {
            folder.path: folder for folder in self.changed
            if filled and folder.digest and folder.path in self.stored.digests
            and self._folder_digest(folder, not_into=filled) == self.stored.digests[folder.path]
        }

    def _folder_digest(self, folder: _Folder, not_into: Collection[str] = ()) -> str:
        """A hash of everything saved for *folder*, or "" when a file in it could not be read.

        Without the calls that lead into the files *not_into*.
        """
        if any(f.rel_path in self.unread for f in folder.files):
            return ""
        rows = [
            [
                f.rel_path, f.role, f.description, f.file_mtime, f.stack_root, f.test_runner,
                f.rel_path in self.truncated,
                sorted(
                    [s.name, s.parent, s.kind, s.line_no, s.signature, s.docstring[:120], s.decorator,
                       *([s.proof_hash] if s.proof_hash else [])]
                    for s in self.symbols.get(f.rel_path, ())
                ),
                *(
                    sorted(
                        [e["source_path"], e["target_path"]] for e in edges.get(f.rel_path, ())
                        if edges is not self.calls or _file_of(e["target_path"]) not in not_into
                    )
                    for edges in (self.imports, self.tests, self.calls)
                ),
            ]
            for f in folder.files
        ]
        return _digest([_DIGEST_VERSION, self.prune_calls, rows])

    def _read_stored(self) -> _Stored:
        mtimes: dict[str, float] = {}
        scanned: set[str] = set()
        directories: dict[str, str] = {}
        digests: dict[str, str] = {}
        project_digest = ""
        adopted: set[str] = set()
        rows = self.writer.stored_files_and_folders(self.name, self.project_id)
        for row in rows:
            path, role = str(row["path"]), str(row["role"])
            if row.get("digest"):
                digests[path] = str(row["digest"])
            if role == "directory":
                directories[path] = str(row.get("content") or "")
            elif role == "project":
                project_digest = str(row.get("project_digest") or "")
            elif role in _FILE_ROLES or row.get("source") == STRUCTURE_SOURCE:
                scanned.add(path)
                mtimes[path] = float(row.get("mtime") or 0.0)
        for row in self.writer.rows_to_adopt(self.name, self.project_id):
            path, role = str(row["path"]), str(row["role"])
            adopted.add(path)
            if role == "directory":
                directories[path] = ""
            elif role in ("project", "dependency", "endpoint"):
                project_digest = ""
            elif role in _FILE_ROLES or (role == "document" and row.get("source") == STRUCTURE_SOURCE):
                scanned.add(path)
                mtimes[path] = 0.0
            digests.pop(path, None)
            digests.pop(_folder_of(_file_of(path)), None)
        return _Stored(mtimes, scanned, directories, digests, project_digest, adopted, _truncated(rows))

    # -- planning ---------------------------------------------------------------------------

    def steps(self) -> list[SaveStep]:
        total = len(self.folders)
        units = [[self._open(total)], *self._listing(), *self._folder_units(), *self._relinked_digests(),
                 *self._deletions(),
                 *self._project_rows()]
        packed = self._pack(units)
        pending = len(self.changed) + len(self.relinked)
        steps = []
        for position, ops in enumerate(packed):
            pending -= sum(op.done for op in ops)
            steps.append(SaveStep(self.scan, tuple(ops), pending, position == len(packed) - 1))
        logger.info(
            "Structure save planned: project=%s folders=%d changed=%d steps=%d",
            self.name, total, len(self.changed), len(steps),
        )
        return steps

    @staticmethod
    def _pack(units: list[list[_Op]]) -> list[list[_Op]]:
        """Group *units* into transactions in order, splitting a unit only when it fits none."""
        packed: list[list[_Op]] = [[]]
        room = STEP_COST_KB
        for unit in units:
            cost = sum(op.cost for op in unit)
            for part in [unit] if cost <= STEP_COST_KB else [[op] for op in unit]:
                cost = sum(op.cost for op in part)
                if cost > room and packed[-1]:
                    packed.append([])
                    room = STEP_COST_KB
                packed[-1].extend(part)
                room -= cost
        return packed

    def _open(self, total: int) -> _Op:
        def apply(writer: StructureGraphWriter) -> _Counts:
            if self.stored.adopted:
                writer.adopt_rows(self.name, self.project_id)
            writer.merge_project_entity(self.scan, **{
                key: self.stamps[key] for key in ("session_id", "user_id", "now")
            })
            writer.open_folder_save(self.scan, total)
            return 1, 0

        return _Op(STEP_COST_KB if self.stored.adopted else _FILE_KB, apply)

    def _row(self, path: str, role: str, name: str, content: str, **extra: str | float) -> dict[str, Any]:
        return {
            "uuid": str(uuid4()), "structure_path": path, "structure_role": role, "name": name,
            "content": content, **self.stamps, **extra,
        }

    def _file_row(self, entry: FileEntry, mtime: float) -> dict[str, Any]:
        return self._row(
            entry.rel_path, entry.role, entry.rel_path.rsplit("/", 1)[-1],
            entry.description or entry.rel_path,
            file_mtime=mtime, structure_stack_root=entry.stack_root or "",
            structure_test_runner=entry.test_runner or "",
        )

    def _listing(self) -> Iterator[list[_Op]]:
        """Folders and files that are not stored yet, so every import has both its ends.

        A file gets its time only with its folder: until then a scan must see it as not saved.
        """
        rows: list[dict[str, Any]] = []
        for directory in self.directories:
            path = directory.rel_path
            content = directory.purpose or f"Directory: {path}"
            if self.stored.directories.get(path) != content:
                rows.append(self._row(path, "directory", path.rstrip("/").rsplit("/", 1)[-1], content))
        rows += [
            self._file_row(entry, 0.0) for entry in self.scan.files
            if entry.rel_path not in self.stored.scanned or entry.rel_path in self.stored.adopted
        ]
        rows.sort(key=lambda row: row["structure_path"])  # a folder before what it contains
        for part in _slices(rows, STEP_COST_KB // _FILE_KB):
            yield [_Op(len(part) * _FILE_KB, lambda writer, part=part: (
                writer.merge_rows(list(part)),
                writer.write_links(self.name, "CONTAINS", [
                    _edge(_folder_of(row["structure_path"].rstrip("/")), row["structure_path"])
                    for row in part
                ]),
            ))]

    def _folder_units(self) -> Iterator[list[_Op]]:
        changed = {folder.path for folder in self.changed}
        done = self.folders.keys() - changed
        into = self._calls_into(changed)
        for folder in self.changed:
            yield self._folder_ops(folder, [
                edge for edge in into.get(folder.path, ())
                if _folder_of(_file_of(edge["source_path"])) in done
            ])
            done.add(folder.path)

    def _relinked_digests(self) -> Iterator[list[_Op]]:
        """After the folders that got the new functions: a save that stops before knows of no new call yet."""
        rows = [{"path": folder.path, "digest": folder.digest} for folder in self.relinked.values()]
        for part in _slices(rows, STEP_COST_KB // _FILE_KB):
            yield [_Op(len(part) * _FILE_KB, lambda writer, part=part: (
                writer.set_folder_digests(self.name, list(part)), (0, 0)
            )[1], done=len(part))]

    def _calls_into(self, changed: set[str]) -> dict[str, list[_Edge]]:
        """Calls from another folder into each changed one, for functions that may be new to it.

        A folder with a stored digest was complete, so its stored functions have their callers.
        Without one the last save may have stopped between a function and the calls into it.
        """
        complete = [
            f.rel_path for path in changed if self.stored.digests.get(path)
            for f in self.folders[path].files
        ]
        has_callers = self.writer.stored_symbol_paths(self.name, self.project_id, complete)
        into: dict[str, list[_Edge]] = defaultdict(list)
        for edges in self.calls.values():
            for edge in edges:
                target = _folder_of(_file_of(edge["target_path"]))
                if (
                    target in changed and edge["target_path"] not in has_callers
                    and target != _folder_of(_file_of(edge["source_path"]))
                ):
                    into[target].append(edge)
        return into

    def _folder_ops(self, folder: _Folder, into: list[_Edge]) -> list[_Op]:
        chunks: list[list[FileEntry]] = [[]]
        cost = 0
        for entry in folder.files:
            entry_cost = self._file_cost(entry)
            if chunks[-1] and cost + entry_cost > STEP_COST_KB:
                chunks.append([])
                cost = 0
            chunks[-1].append(entry)
            cost += entry_cost
        ops = [
            _Op(sum(map(self._file_cost, chunk)), lambda writer, chunk=chunk: self._save_files(writer, chunk))
            for chunk in chunks
        ]
        if len(chunks) > 1:
            ops.insert(0, _Op(0, lambda writer: self._set_digest(writer, folder.path, None)))
            position = {f.rel_path: i for i, chunk in enumerate(chunks) for f in chunk}
            into = into + [
                edge for f in folder.files for edge in self.calls.get(f.rel_path, ())
                if position.get(_file_of(edge["target_path"]), -1) > position[f.rel_path]
            ]
        # Before the digest: a save that stops in between must find this folder unfinished.
        ops += [
            _Op(len(part) * _LINK_KB, lambda writer, part=part: (
                0, writer.write_links(self.name, "CALLS", list(part))
            ))
            for part in _slices(into, STEP_COST_KB // (2 * _LINK_KB))
        ]
        ops.append(_Op(0, lambda writer: self._set_digest(writer, folder.path, folder.digest or None), done=1))
        return ops

    def _file_cost(self, entry: FileEntry) -> int:
        path = entry.rel_path
        links = len(self.imports.get(path, ())) + len(self.tests.get(path, ())) + len(self.calls.get(path, ()))
        return _FILE_KB + len(self.symbols.get(path, ())) * _SYMBOL_KB + links * _LINK_KB

    def _set_digest(self, writer: StructureGraphWriter, path: str, digest: str | None) -> _Counts:
        writer.set_folder_digest(self.name, path, digest)
        return 0, 0

    def _save_files(self, writer: StructureGraphWriter, files: list[FileEntry]) -> _Counts:
        """Everything that belongs to *files*, with what is no longer found taken away."""
        stored = self.stored.file_mtimes
        read = [f for f in files if f.rel_path not in self.unread]
        paths = [f.rel_path for f in read]
        symbols = [s for path in paths for s in self.symbols.get(path, ())]
        writer.delete_symbols_not_in(self.name, self.project_id, {
            path: [symbol_structure_path(s.file_path, s.name, s.parent) for s in self.symbols.get(path, ())]
            for path in paths if path in stored
        })
        entities = writer.merge_rows([self._file_row(f, f.file_mtime) for f in files])
        writer.mark_truncated_files(self.name, {path: path in self.truncated for path in paths})
        new_symbols, edges = writer.merge_symbols(symbols, **self.stamps)
        entities += new_symbols
        for rel_type, by_file in (("IMPORTS", self.imports), ("TESTS", self.tests)):
            current = [edge for f in files for edge in by_file.get(f.rel_path, ())]
            edges += writer.write_links(self.name, rel_type, current)
            if known := [path for path in paths if path in stored]:  # a new file has nothing to take away
                writer.delete_links_not_in(
                    self.name, rel_type, current, self.project_id, sources=known,
                    scanned=self.paths if self.scan.partial_index else None,
                )
        calls = [edge for path in paths for edge in self.calls.get(path, ())]
        edges += writer.write_links(self.name, "CALLS", calls)
        if self.prune_calls:
            keep: dict[str, list[str]] = {
                symbol_structure_path(s.file_path, s.name, s.parent): [] for s in symbols if s.kind != "class"
            }
            for edge in calls:
                keep.setdefault(edge["source_path"], []).append(edge["target_path"])
            writer.delete_calls_not_in(self.name, keep, self.project_id)
        writer.note_files_changed(
            self.name, self.project_id,
            edited=[
                f.rel_path for f in read
                # FalkorDB replies with 15 digits of a time, about a hundredth of a millisecond.
                if (before := stored.get(f.rel_path)) and abs(before - f.file_mtime) > 0.0001
            ],
            unread=[f.rel_path for f in files if f.rel_path in self.unread],
        )
        return entities, edges

    def _deletions(self) -> Iterator[list[_Op]]:
        """Files and folders that are gone.

        Files are judged by the walk, which sees every file, not by the list a limit cut short. A
        scan that does not say what its limit left out deletes nothing.
        """
        if self.scan.partial_index and self.scan.capped_files is None:
            return
        gone = sorted(self.stored.scanned - set(self.paths) - set(self.scan.capped_files or ()))
        counts = self.writer.stored_symbol_counts(self.name, self.project_id, gone)
        part: list[str] = []
        cost = 0
        parts: list[tuple[int, list[str]]] = []
        for path in gone:
            path_cost = _FILE_KB + counts.get(path, 0) * _SYMBOL_KB
            if part and cost + path_cost > STEP_COST_KB:
                parts.append((cost, part))
                part, cost = [], 0
            part.append(path)
            cost += path_cost
        if part:
            parts.append((cost, part))
        for cost, part in parts:
            yield [_Op(cost, lambda writer, part=part: (
                writer.delete_files(self.name, part, self.project_id), (0, 0)
            )[1])]
        # An empty list means a walk that failed to say, never a project without folders.
        kept = {d.rel_path for d in self.directories}
        stale = sorted(self.stored.directories.keys() - kept) if kept else []
        for rows in _slices(stale, STEP_COST_KB // _FILE_KB):
            yield [_Op(len(rows) * _FILE_KB, lambda writer, rows=rows: (
                writer.delete_directories(self.name, list(rows), self.project_id), (0, 0)
            )[1])]

    def _nested_links_wrong(self) -> bool:
        """True when the stored CONTAINS_REPO links disagree with the resolved nested targets."""
        if not self.nested_targets:
            return False
        return nested_links_wrong(self.writer.neo4j, self.name, self.nested_targets)

    def _project_rows(self) -> Iterator[list[_Op]]:
        """What belongs to the project as a whole: dependencies, endpoints and other projects."""
        scan = self.scan
        complete = not scan.partial_index
        digest = _digest([_DIGEST_VERSION, complete, bool(self.unread), [
            sorted(scan.dependencies),
            sorted([e.file_path, e.name, e.kind] for e in scan.endpoints),
            sorted([r.target_project, r.mechanism, r.evidence] for r in scan.cross_project_refs),
            sorted([n.rel_path, n.name] for n in scan.nested_repos),
        ]])
        if digest == self.stored.project_digest and not self._nested_links_wrong():
            return
        rows = [
            (self._row(f"dep:{dep}", "dependency", dep, f"Dependency: {dep}"), "DEPENDS_ON")
            for dep in scan.dependencies
        ] + [
            (self._row(f"endpoint:{e.file_path}:{e.name}", "endpoint", e.name,
                       f"{e.kind}: {e.name} in {e.file_path}"), "EXPOSES")
            for e in scan.endpoints
        ]
        for part in _slices(rows, STEP_COST_KB // _FILE_KB):
            yield [_Op(len(part) * _FILE_KB, lambda writer, part=part: (
                writer.merge_rows([row for row, _ in part]),
                sum(
                    writer.write_links(self.name, rel_type, [
                        _edge(".", row["structure_path"]) for row, kind in part if kind == rel_type
                    ])
                    for rel_type in ("DEPENDS_ON", "EXPOSES")
                ),
            ))]

        def finish(writer: StructureGraphWriter) -> _Counts:
            linked = writer.write_other_projects(
                scan, session_id=self.stamps["session_id"], user_id=self.stamps["user_id"],
                now=self.stamps["now"], prune_calls=self.prune_calls,
                nested_targets=self.nested_targets,
            )
            if complete:
                # A file that was not read reported no endpoints.
                for role in ("dependency",) if self.unread else ("dependency", "endpoint"):
                    writer.delete_role_not_in(
                        self.name, role,
                        [row["structure_path"] for row, _ in rows if row["structure_role"] == role],
                        self.project_id,
                    )
            writer.set_project_rows_digest(self.name, digest)
            return 0, linked

        yield [_Op(_FILE_KB, finish)]
