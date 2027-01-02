"""Scan result dataclasses, constants, and contained-read helpers.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from contextvars import ContextVar
from dataclasses import (
    dataclass,
    field,
)
from pathlib import Path

from menhir.infrastructure.path_containment import check_contained_regular_file
from menhir.infrastructure.text_io import read_text_utf8


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.project_scanner")


class ScanReadError(RuntimeError):
    """A required source file could not be read, so absence cannot authorize pruning."""


class ScanPathRefused(OSError):
    """A path resolves outside the scan root or is not a regular file; treated as absent.

    An OSError so callers' existing absent-file handling applies. Raised outside the
    ScanReadError wrapping, which would otherwise abort the whole scan.
    """


# The root of the scan in progress. Every scanner read checks against it, including fixed-name
# reads (README.md, pyproject.toml) and files swapped after the walk.
_SCAN_ROOT: ContextVar[Path | None] = ContextVar("menhir_scan_root", default=None)
# The files the walk selected also control fixed-name reads (README, dependencies, go.mod).
# None only outside a scan (direct calls to the read helpers).
_SELECTED_FILES: ContextVar[dict[Path, int] | None] = ContextVar("menhir_selected_files", default=None)


def _refuse_uncontained(path: str | Path) -> None:
    if not os.path.lexists(path):
        return  # a missing file keeps its ordinary read error
    selected = _SELECTED_FILES.get()
    if selected is not None:
        file = Path(path)
        if file not in selected:
            raise ScanPathRefused("File excluded by scan selection")
        # An edit during the scan is normal for a live checkout (the binding marks it dirty); a
        # swap for a link or a growth past the size limit would void the selection decision.
        if file.resolve() != file or file.stat().st_size > _MAX_FILE_BYTES:
            raise ScanReadError("Selected file changed during scan")
    root = _SCAN_ROOT.get()
    if root is not None:
        try:
            contained = check_contained_regular_file(path, root)
        except OSError as error:
            # Not proof of absence: refuse the scan rather than treat the file as missing.
            raise ScanReadError(f"Project scan could not examine {path}: {error}") from error
        if not contained:
            raise ScanPathRefused(f"{path} is not a regular file inside the scan root")
        return
    try:
        regular = stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return
    if not regular:
        raise ScanPathRefused(f"{path} is not a regular file")


def _is_dir_link(path: str) -> bool:
    """True for a symlinked directory or a Windows junction (including volume mount points)."""
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))


def _read_text_for_scan(path: str | Path) -> str:
    _refuse_uncontained(path)
    try:
        return read_text_utf8(path)
    except OSError as error:
        raise ScanReadError(f"Project scan could not read {path}: {error}") from error


def _getsize_for_scan(path: str | Path) -> int:
    _refuse_uncontained(path)
    try:
        return os.path.getsize(path)
    except OSError as error:
        raise ScanReadError(f"Project scan could not stat {path}: {error}") from error

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class DirEntry:
    rel_path: str
    purpose: str = ""


@dataclass
class FileEntry:
    rel_path: str
    role: str = "file"          # file | entrypoint | config | test | endpoint
    description: str = ""
    symbols_truncated: bool = False
    file_mtime: float = 0.0     # mtime at scan time — used for incremental write diff
    stack_root: str = ""        # nearest stack root of the file's language ("." = repo root) (#681)
    test_runner: str = ""       # the test runner at that root (#681)


@dataclass
class ImportEdge:
    source_path: str            # importing file (relative)
    target_path: str            # imported file (relative)


@dataclass
class TestEdge:
    test_path: str
    source_path: str


@dataclass
class EndpointEntry:
    name: str                   # e.g. "add_memory", "/api/cards"
    file_path: str
    kind: str = "unknown"       # mcp_tool | http_route | cli_command


@dataclass
class CrossProjectRef:
    target_project: str
    mechanism: str              # http | shared_db | import
    evidence: str


@dataclass
class NestedRepo:
    """A git repository nested inside the scanned one — a boundary, not a subtree.

    Recorded rather than silently dropped: declining to index another repo's files is correct,
    but the containment itself is a true structural fact and the only interesting thing about
    an umbrella directory.
    """
    rel_path: str               # umbrella-relative, e.g. "menhir"
    name: str                   # directory basename == the child's project name on ingest


@dataclass
class SymbolEntry:
    file_path: str              # relative to project root
    name: str                   # unqualified function/class name
    kind: str                   # "function" | "class" | "method" | "theorem" | "lemma"
    line_no: int
    signature: str              # "def foo(x: int) -> bool"
    docstring: str              # first line of docstring, or ""
    parent: str                 # class name if method, else ""
    decorator: str = ""         # "property" | "classmethod" | "staticmethod" | ""
    proof_hash: str = ""        # Lean source evidence, never proof text


@dataclass
class CallEdge:
    caller_path: str            # fully qualified symbol path: file::Class.method or file::func
    callee_path: str            # fully qualified symbol path of callee


@dataclass
class NameUse:
    """Uses of a Python function's name that no call link shows, see `project_scanner_name_uses`."""

    name: str
    uses: int                   # every use of the name, calls included
    unmatched: int              # calls whose target is not certain, and uses that are not calls


@dataclass
class ProjectScanResult:
    name: str
    root_path: str
    stack: str
    description: str
    directories: list[DirEntry] = field(default_factory=list)
    files: list[FileEntry] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    imports: list[ImportEdge] = field(default_factory=list)
    test_edges: list[TestEdge] = field(default_factory=list)
    endpoints: list[EndpointEntry] = field(default_factory=list)
    cross_project_refs: list[CrossProjectRef] = field(default_factory=list)
    scan_fingerprint: str = ""
    #: CF-257. The identity this scan writes under, settled before the write and carried here so
    #: every writer under `write_project` stamps it without threading a parameter through four
    #: batch helpers. Declared rather than attached dynamically so it survives `asdict` across the
    #: transport boundary -- dropping it there broke the deprecated compat writer entirely.
    project_id: str | None = None
    #: The claim generation the identity was settled under (CF-257). Carried on the scan so the
    #: write boundary can prove the binding has not changed hands since; an id alone cannot.
    identity_generation: int | None = None
    #: Graph-issued ordering token obtained before traversal. A late scan may publish only while
    #: this is still the identity's latest issued scan generation.
    scan_generation: int | None = None
    #: Names the summary this scan's caller is to save, and where (`narrative_marker`). None when
    #: nobody saves one, as for a background rescan: the stored value is then kept (#1810).
    narrative_marker: str | None = None
    symbols: list[SymbolEntry] = field(default_factory=list)
    truncated_symbol_files: list[str] = field(default_factory=list)
    call_edges: list[CallEdge] = field(default_factory=list)
    name_uses: list[NameUse] | None = None  # None: made by a scanner that did not count them
    # Files listed in `files` whose imports, calls or project references this scan could not read (vanished mid-scan,
    # refused as an out-of-root link). Their stored edges are not evidence-free to prune (#680).
    import_sources_unread: list[str] = field(default_factory=list)
    # Files that import project code in a way the scanner cannot follow to a file, so what they use is unknown.
    files_unfollowed_imports: int = 0
    # Coverage accounting. Three counts, not one ratio: `files_indexed / files_discovered`
    # would mark every project permanently partial once documentation is intentionally
    # excluded. Truncation is `files_indexed < files_eligible`.
    files_discovered: int = 0
    files_eligible: int = 0
    files_indexed: int = 0
    nested_repos: list[NestedRepo] = field(default_factory=list)
    # The git commit this scan describes, for Beacon's evidence binding. `indexed_dirty` is True
    # when the working tree had uncommitted changes (or HEAD moved during the scan): then the
    # indexed content is not that commit and the binding must not be served. Empty/False when
    # the root is not a git repository.
    indexed_commit: str = ""
    indexed_repository: str = ""
    indexed_dirty: bool = False
    # Policy omissions precede the scanner's discovery / eligibility / cap counts.
    omitted_files: int = 0
    # Eligible files the file cap left out of `files`: still on disk, so nothing may delete them. None
    # when the scan does not say (an uploaded observation), which proves no file gone either.
    capped_files: list[str] | None = None
    # The folders whose functions are kept, when someone chose them. Empty: as many as the symbol cap allows.
    # None when the scan does not say, which leaves the stored choice alone.
    function_folders: list[str] | None = None
    # The folders that Menhir filled in by itself, which keep all their functions too (services/structure_fill.py).
    filled_folders: list[str] | None = None
    # The folders at the top of the project in which the files left out for their number of functions lie,
    # "." for files in none. None when the scan does not say.
    folders_without_functions: list[str] | None = None

    @property
    def partial_index(self) -> bool:
        """True when the cap dropped eligible files, so the index is incomplete.

        Derived, not stored: `dataclasses.asdict` serializes fields only, so this does NOT
        appear in the JSON payload crossing the backend boundary. That is intentional -- the
        three counts are the source of truth and this is recomputed on reconstruction. Read it
        off the object or recompute from the counts; never expect `payload["partial_index"]`.
        """
        return self.files_indexed < self.files_eligible


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ALWAYS_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "build", "dist",
    ".mypy_cache", ".pytest_cache", ".tox", ".eggs", "egg-info", ".idea",
    ".vscode", ".gradle", ".next", "target", ".ruff_cache", "htmlcov",
}

# Artifact directories pruned ONLY at the repository root. These names are too generic to
# prune by basename at any depth: `_ALWAYS_SKIP_DIRS` is matched against the bare directory
# name during the walk, so putting "logs" there would delete a legitimate `src/<pkg>/logs/`
# package from the index of every project that has one.
_ROOT_ONLY_SKIP_DIRS = {"results", "logs", "coverage"}

_CONFIG_EXTENSIONS = {".toml", ".yaml", ".yml", ".json", ".cfg", ".ini"}
_CONFIG_NAMES = {
    "CLAUDE.md", "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "Makefile", "Taskfile.yml", "Procfile",
}

_ENTRYPOINT_NAMES = {"__main__.py", "main.py", "app.py", "bot.py", "server.py", "manage.py", "cli.py"}

# Runaway guard, not a routine constraint. Sized to sit above a large real project's
# eligible-file count (menhir: 3,281 in December 2026; all of Linux: 78,040).
# When it DOES bind, `partial_index` is set and consumers qualify or refuse completeness-sensitive
# answers rather than reporting absence as fact.
# GLN (9924a35) has 129,497 Lean files. Leave room for growth without raising remote budgets.
_MAX_KEY_FILES = 150_000
# Functions and classes cost far more than files. Past this a file keeps its node, imports and test
# links but not its symbols, tests first (`_extract_within_budget`). Saving is no longer what bounds
# it (`structure_publication` keeps a transaction small at any size): the scan holds everything in
# memory at once.
_MAX_SYMBOLS = 100_000
# What a remote client scans, so that it fits the 32 MB observation limit: menhir encodes to about
# 3 KB per file (`encode_project` sends fewer symbols when a denser project is still too large).
REMOTE_MAX_KEY_FILES = 5000
REMOTE_MAX_SYMBOLS = 20_000
_MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MB — skip files larger than this to avoid memory bloat

# Bumped whenever eligibility, priority, or cap semantics change. Folded into the scan
# fingerprint so a rules change invalidates every stored fingerprint and forces a re-scan --
# otherwise the path+mtime fingerprint is unchanged, ingest skips as "unchanged", and existing
# graphs keep their truncated state forever.
# v29 (#2057): derive MCP endpoint names from Python class attributes, excluding examples.
# v28 (#2055): retain Python classes across the 256-symbol threshold and mark only actual omissions.
# v27 (#1880, #1881): bind Lean declarations to their proof source.
# v26 (#1864): index Lean theorem and lemma declarations as symbols.
# v25 (#1864): include Lean imports and rescan projects truncated by the old local file cap.
# v24 (#1487): local scans keep 10,000 files and 100,000 symbols, saved folder by folder.
# v23 (#909): Spring endpoints are named "<METHOD> /x", so two methods on one path are two.
# v22: C calls reach the one definition another file links in, and very deeply nested files scan.
# v21 (#1487): outside Python, 200 functions per file, functions held in objects, and calls that follow
# constructors, JSX, objects and types.
# v20 (#1523, #1524): Rust `use` trees resolve to files, and a call whose name matches
# several files gets no guessed edge.
# v19 (#1487): TypeScript and JavaScript imports follow path aliases, packages in the repository and re-exports.
# v18: how often a function's name is used where no call link shows it.
# v17 (#908, #1353): Python call links follow types, constructors, re-exports and nested functions.
# v16 (#1487): the file cap is 5,000 and drops data files before tests; 20,000 symbols per project.
# v15 (#814): more credential names and secret directories (`.ssh/`, `.aws/`,
# `.config/gcloud/` and others) are omitted, also from local ingest.
# v14: one file-selection ruleset for local ingest and client scans (git file list incl. untracked;
# secret, symlink, unrepresentable and oversize files omitted). v13: tree-sitter signatures end
# where the body starts. v12: ast imports, per-directory stack, ranked test links #681.
SCANNER_SCHEMA_VERSION = 29
# (v11: text literals elided from stored signature defaults)
# (v9: the legacy `.agent/project-id` identity file is scan-invisible)

# Beacon publication and evidence scratch files live at the repository root. They are
# outputs/coordination state derived from a scan, never project source. Letting them back into
# discovery makes the scan fingerprint self-referential: every refresh changes an mtime, which
# forces another ingest and another refresh forever. The prefixes are deliberately root-only so
# a legitimate nested file with the same basename remains visible.
_BEACON_ROOT_FILES = {"beacon.generated.yaml", ".beacon.generated.lock"}
_BEACON_ROOT_PREFIXES = (".beacon.generated.", ".beacon-evidence-")


def _is_beacon_root_artifact(relative_path: str) -> bool:
    """Return whether *relative_path* is Beacon-owned generated/scratch state."""
    return "/" not in relative_path and (
        relative_path in _BEACON_ROOT_FILES
        or relative_path.startswith(_BEACON_ROOT_PREFIXES)
    )

#: CF-257's legacy per-checkout identity file. Identity lives in the graph now and Menhir never
#: writes it; files earlier versions left behind are Menhir state, not project content.
_LEGACY_IDENTITY_FILE = ".agent/project-id"

# --- Eligibility: an ordered deny-list. First match wins. ---------------------------------
# Step 2 (preserve) runs BEFORE step 3 (extension exclusions) so that structural manifests are
# not lost to a blanket extension rule -- `CLAUDE.md` to `.md`, `uv.lock` to `.lock`, and most
# importantly `requirements.txt` to `.txt`, which `_parse_dependencies` reads line by line.
_MANIFEST_PATTERN = re.compile(
    r"^(requirements.*\.txt|constraints.*\.txt|.*\.lock|package-lock\.json)$", re.IGNORECASE
)
_DOC_EXTENSIONS = {".md", ".rst", ".txt", ".log"}
_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar",
    ".whl", ".so", ".dll", ".dylib", ".pyc", ".pyo", ".bin",
    ".db", ".sqlite", ".sqlite3", ".pma",
}  # NOTE: `.lock` is deliberately absent -- lockfiles are preserved as manifests above.
# Data carries no symbols, imports or tests, so a binding cap drops it first (`_cap_files`).
_DATA_EXTENSIONS = {".json", ".jsonl", ".ndjson", ".geojson", ".csv", ".tsv", ".snap"}

# Windows reserved device names — cause os.path.relpath / Path() to fail
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

# Stack detection by config file presence
_STACK_SIGNALS: list[tuple[str, str]] = [
    ("pyproject.toml", "python"),
    ("setup.py", "python"),
    ("requirements.txt", "python"),
    ("package.json", "typescript"),
    ("build.gradle", "java"),
    ("build.gradle.kts", "kotlin"),
    ("Cargo.toml", "rust"),
    ("go.mod", "go"),
    ("pom.xml", "java"),
]

# Port -> project name mapping for cross-project ref detection.
#
# Empty by default: this shipped one operator's project names (and a service that no longer
# exists) as though they were general knowledge, so every other installation got wrong
# attributions for ports it happened to use. Populate it per deployment if that mapping is
# wanted; nothing here can be right for everyone.
_KNOWN_PORTS: dict[str, str] = {}
