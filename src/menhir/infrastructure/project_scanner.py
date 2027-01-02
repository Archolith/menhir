"""Deterministic project directory scanner for structural graph ingestion.

Split into topic modules (project_scanner_core and the project_scanner_<topic>
sections); this facade owns the ProjectScanner class and re-exports the
original module surface so existing imports are unchanged.
"""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from menhir.infrastructure.git_binding import read_git_binding as _read_git_binding
from menhir.infrastructure.path_containment import (
    check_contained_regular_file,
    is_contained_dir,
)

from menhir.infrastructure.project_scanner_core import (
    logger,
    ScanReadError,
    ScanPathRefused,
    _SCAN_ROOT,
    _SELECTED_FILES,
    _refuse_uncontained,
    _is_dir_link,
    _read_text_for_scan,
    _getsize_for_scan,
    DirEntry,
    FileEntry,
    ImportEdge,
    NameUse,
    TestEdge,
    EndpointEntry,
    CrossProjectRef,
    NestedRepo,
    SymbolEntry,
    CallEdge,
    ProjectScanResult,
    _ALWAYS_SKIP_DIRS,
    _ROOT_ONLY_SKIP_DIRS,
    _CONFIG_EXTENSIONS,
    _CONFIG_NAMES,
    _ENTRYPOINT_NAMES,
    _MAX_KEY_FILES,
    _MAX_SYMBOLS,
    _MAX_FILE_BYTES,
    SCANNER_SCHEMA_VERSION,
    _BEACON_ROOT_FILES,
    _BEACON_ROOT_PREFIXES,
    _is_beacon_root_artifact,
    _LEGACY_IDENTITY_FILE,
    _MANIFEST_PATTERN,
    _DOC_EXTENSIONS,
    _BINARY_EXTENSIONS,
    _DATA_EXTENSIONS,
    _WINDOWS_RESERVED,
    _STACK_SIGNALS,
    _KNOWN_PORTS,
)
from menhir.infrastructure.scan_memory import ScanMemory
from menhir.infrastructure.scan_memory_python import RememberedPythonLinks
from menhir.infrastructure.project_scanner_selection import (
    ScanSelectionRefused,
    SelectionRules,
    read_git_candidates,
)
from menhir.infrastructure.project_scanner_classification import (
    _load_gitignore,
    _matches_gitignore,
    _classify_file_role,
    _is_root_level,
    _AGENT_ORIENTATION_DOCS,
    _infer_description,
    _infer_dir_purpose,
    _detect_stack,
    _read_project_description,
    _first_paragraph,
)
from menhir.infrastructure.project_scanner_dependencies import (
    _parse_dependencies,
    _parse_python_deps,
    _parse_node_deps,
    _parse_gradle_deps,
    _SIGNAL_FAMILY,
    _EXTENSION_FAMILY,
    _SIGNAL_TEST_RUNNERS,
    _FAMILY_FALLBACK_RUNNERS,
    _WEAK_PACKAGE_SIGNALS,
    StackRoot,
    _detect_stack_roots,
    _file_family,
    _stack_root_for,
    _js_test_runner,
    _stamp_stacks,
    _gradle_command,
)
from menhir.infrastructure.project_scanner_calls import _MAX_CALLS_PER_SYMBOL, _PyCallResolver
from menhir.infrastructure.project_scanner_imports import (
    _PyImport,
    _FROM_RE,
    _IMPORT_RE,
    _python_imports,
    _python_imports_by_line,
    _module_names,
    _PyModuleIndex,
    _shared_dir_depth,
    _resolve_python_import,
    _analyze_python_imports,
    _parse_imports,
)
from menhir.infrastructure.project_scanner_edges import (
    _detect_test_edges,
    _detect_endpoints,
    _detect_cross_project_refs,
    _find_sibling_projects,
)
from menhir.infrastructure.project_scanner_symbols import (
    _CODE_EXTENSIONS,
    _is_nested_repo,
    _is_independent_clone,
    is_eligible_file,
    _cap_files,
    _is_data_file,
    _SYMBOL_PER_FILE_CAP,
    _sym_path,
    _extract_module_docstring,
    _extract_symbols,
    _extract_within_budget,
    clean_function_folders,
    _make_symbol,
    _ElideTextLiterals,
    _signature_args,
    _build_signature,
    _detect_decorator,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.project_scanner.
if TYPE_CHECKING:
    from menhir.infrastructure.polyglot_treesitter import FileImports, JsModules, PolyglotImports


__all__ = [
    'CallEdge',
    'CrossProjectRef',
    'DirEntry',
    'EndpointEntry',
    'FileEntry',
    'ImportEdge',
    'NameUse',
    'NestedRepo',
    'ProjectScanResult',
    'ProjectScanner',
    'SCANNER_SCHEMA_VERSION',
    'ScanPathRefused',
    'ScanReadError',
    'ScanSelectionRefused',
    'StackRoot',
    'SymbolEntry',
    'TestEdge',
    'identity_counts',
    '_AGENT_ORIENTATION_DOCS',
    '_ALWAYS_SKIP_DIRS',
    '_BEACON_ROOT_FILES',
    '_BEACON_ROOT_PREFIXES',
    '_BINARY_EXTENSIONS',
    '_DATA_EXTENSIONS',
    '_CODE_EXTENSIONS',
    '_CONFIG_EXTENSIONS',
    '_CONFIG_NAMES',
    '_DOC_EXTENSIONS',
    '_ENTRYPOINT_NAMES',
    '_EXTENSION_FAMILY',
    '_ElideTextLiterals',
    '_FAMILY_FALLBACK_RUNNERS',
    '_FROM_RE',
    '_IMPORT_RE',
    '_KNOWN_PORTS',
    '_LEGACY_IDENTITY_FILE',
    '_MANIFEST_PATTERN',
    '_MAX_CALLS_PER_SYMBOL',
    '_MAX_FILE_BYTES',
    '_MAX_KEY_FILES',
    '_MAX_SYMBOLS',
    '_PyImport',
    '_PyModuleIndex',
    '_ROOT_ONLY_SKIP_DIRS',
    '_SCAN_ROOT',
    '_SIGNAL_FAMILY',
    '_SIGNAL_TEST_RUNNERS',
    '_STACK_SIGNALS',
    '_SYMBOL_PER_FILE_CAP',
    '_WEAK_PACKAGE_SIGNALS',
    '_WINDOWS_RESERVED',
    '_analyze_python_imports',
    '_build_signature',
    '_cap_files',
    '_is_data_file',
    '_classify_file_role',
    '_detect_cross_project_refs',
    '_detect_decorator',
    '_detect_endpoints',
    '_detect_stack',
    '_detect_stack_roots',
    '_detect_test_edges',
    '_PyCallResolver',
    '_extract_module_docstring',
    '_extract_symbols',
    '_extract_within_budget',
    '_file_family',
    '_find_sibling_projects',
    '_first_paragraph',
    '_getsize_for_scan',
    '_gradle_command',
    '_infer_description',
    '_infer_dir_purpose',
    '_is_beacon_root_artifact',
    '_is_dir_link',
    '_is_independent_clone',
    '_is_nested_repo',
    '_is_root_level',
    '_js_test_runner',
    '_load_gitignore',
    '_make_symbol',
    '_matches_gitignore',
    '_module_names',
    '_parse_dependencies',
    '_parse_gradle_deps',
    '_parse_imports',
    '_parse_node_deps',
    '_parse_python_deps',
    '_python_imports',
    '_python_imports_by_line',
    '_read_project_description',
    '_read_text_for_scan',
    '_refuse_uncontained',
    '_resolve_python_import',
    '_shared_dir_depth',
    '_signature_args',
    '_stack_root_for',
    '_stamp_stacks',
    '_sym_path',
    'is_eligible_file',
    'logger',
]


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

#: Lowers the file cap of every scan in this process, for tests that must make the cap bind.
STRUCTURE_MAX_FILES_ENV = "MENHIR_STRUCTURE_MAX_FILES"


_warned_values: set[str] = set()


def _env_file_cap() -> int | None:
    """The file cap `STRUCTURE_MAX_FILES_ENV` asks for, or None when it is absent, empty or not usable.

    A value that is not a whole number above 0, written in the digits 0 to 9, is not usable. It gets
    one warning per value, naming it.
    """
    raw = os.getenv(STRUCTURE_MAX_FILES_ENV)
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    lowered = int(text) if text.isascii() and text.isdigit() else 0
    if lowered <= 0:
        if raw not in _warned_values:
            _warned_values.add(raw)
            logger.warning(
                "%s=%r is not a whole number above 0; keeping the file cap",
                STRUCTURE_MAX_FILES_ENV, raw,
            )
        return None
    return lowered


def _file_cap(max_files: int | None) -> int:
    """The file cap of one scan: `_MAX_KEY_FILES`, lowered by *max_files* and `STRUCTURE_MAX_FILES_ENV`.

    The variable can only lower the cap. When it is absent, empty or not usable the cap stays.
    """
    cap = _MAX_KEY_FILES if max_files is None else min(max_files, _MAX_KEY_FILES)
    lowered = _env_file_cap()
    return cap if lowered is None else min(cap, lowered)


#: Told the size of each file that can have functions, the chosen folders, the filled ones and how many
#: files use each file, it returns the folders to fill, those included.
Fill = Callable[[Mapping[str, int], list[str], list[str], Mapping[str, int]], list[str]]


def _users_of_files(imports: list[ImportEdge], bindings: Mapping[str, FileImports]) -> dict[str, int]:
    """About how many files use each file: those that import it.

    No file includes a C source file. It counts for the files that include a header with one of its functions.
    """
    users = Counter(edge.target_path for edge in imports)
    declared: dict[str, int] = {}  # function name -> files that include a header which declares it
    for path, bound in bindings.items():
        for name in bound.c_prototypes:
            declared[name] = max(declared.get(name, 0), users[path])
    for path, bound in bindings.items():
        seen_by = [declared.get(name, 0) for name, static in bound.c_functions.items() if not static]
        users[path] = max(users[path], *seen_by, 0)
    return users


def _has_symbols(path: str) -> bool:
    from menhir.infrastructure.polyglot_treesitter import lang_for_path

    return path.endswith((".py", ".lean")) or lang_for_path(path) is not None


def identity_counts(scan: ProjectScanResult) -> dict[str, int]:
    """Count distinct writer keys before publication, independent of declaration counts."""
    return {
        "unique_symbol_paths": len({_sym_path(symbol) for symbol in scan.symbols}),
        "unique_endpoint_paths": len({f"endpoint:{ep.file_path}:{ep.name}" for ep in scan.endpoints}),
    }


class ProjectScanner:
    """Scans a project directory and produces a structured result."""

    def scan(
        self, root: str | Path, name: str | None = None, *,
        max_symbols: int | None = None, max_files: int | None = None, memory: ScanMemory | None = None,
        function_folders: Sequence[str] = (), filled_folders: Sequence[str] = (), fill: Fill | None = None,
    ) -> ProjectScanResult:
        """Scan *root* under the one selection ruleset (see project_scanner_selection).

        *max_symbols* and *max_files* lower the caps, and so does `STRUCTURE_MAX_FILES_ENV`. *memory*
        holds what earlier scans read, so that a file that did not change is not read again. The result
        is the same without it. With *function_folders* only files in those folders keep their
        functions, however many there are. Files in *filled_folders* keep theirs too, and *fill* says
        which folders to add to these in this scan.
        """
        root = Path(root).resolve()
        token = _SCAN_ROOT.set(root)
        selection = _SELECTED_FILES.set({})
        try:
            with memory or ScanMemory() as known:
                return self._scan(
                    root, name,
                    _MAX_SYMBOLS if max_symbols is None else min(max_symbols, _MAX_SYMBOLS),
                    _file_cap(max_files),
                    known, clean_function_folders(function_folders), clean_function_folders(filled_folders), fill,
                )
        finally:
            _SELECTED_FILES.reset(selection)
            _SCAN_ROOT.reset(token)

    def _scan(
        self, root: Path, name: str | None, max_symbols: int, max_files: int, memory: ScanMemory,
        function_folders: list[str], filled_folders: list[str], fill: Fill | None,
    ) -> ProjectScanResult:
        if not root.is_dir():
            raise ValueError(f"Not a directory: {root}")

        project_name = name or root.name
        git = read_git_candidates(root)
        rules = SelectionRules(root, git)
        # Git mode lets Git decide what is ignored; walk mode applies the root's own .gitignore.
        gitignore_patterns = _load_gitignore(root) if git is None else []
        binding_before = _read_git_binding(root, ignore=_is_beacon_root_artifact)

        # Walk and collect
        all_rel_paths: list[str] = []
        dir_set: set[str] = set()
        file_entries: list[FileEntry] = []
        nested_repos: list[NestedRepo] = []

        def _walk_error(error: OSError) -> None:
            # os.walk silently skips unreadable subtrees without onerror. Their absence
            # would otherwise authorize the graph writer to prune previously indexed data.
            raise OSError(f"Project scan could not traverse {error.filename}: {error}") from error

        for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
            # Prune skip dirs in-place. Root-only artifact names are pruned solely at the
            # repository root -- see _ROOT_ONLY_SKIP_DIRS for why they must not apply at depth.
            at_root = os.path.abspath(dirpath) == os.path.abspath(str(root))
            kept_dirs: list[str] = []
            for d in dirnames:
                full_d = os.path.join(dirpath, d)
                if d in _ALWAYS_SKIP_DIRS or (at_root and d in _ROOT_ONLY_SKIP_DIRS):
                    continue
                # Selection runs AFTER the nested-repo boundary check below, so a submodule or
                # clone the Git file list would reject (for example a gitlink absent from the
                # candidate set) is still recorded as containment.
                if _is_nested_repo(full_d):
                    # Boundary, not a subtree: record the containment, do not descend.
                    #
                    # THIS MUST PRECEDE THE GITIGNORE CHECK. An umbrella repo gitignores its
                    # sub-repositories -- that is how an umbrella is set up -- so testing
                    # gitignore first prunes the directory as merely ignored and the boundary is
                    # never recorded. That silently disabled containment for 47 of 49 nested
                    # repos across the four umbrellas once root-anchored patterns began matching.
                    # Being gitignored by the parent is evidence FOR separate-repo status, not
                    # against it. Cache/artifact directories are already gone via the skip-dirs
                    # check above.
                    #
                    # Descent stops for every boundary, but only an independent clone is
                    # recorded as containment -- a worktree is another checkout of a repo the
                    # graph already holds.
                    if _is_independent_clone(full_d):
                        rel = os.path.relpath(full_d, root).replace("\\", "/")
                        nested_repos.append(
                            NestedRepo(rel_path=rel, name=os.path.basename(rel))
                        )
                    continue
                rel_d = os.path.relpath(full_d, root).replace("\\", "/")
                if git is not None:
                    if rel_d not in git.directories:
                        continue
                elif _matches_gitignore(full_d, root, gitignore_patterns):
                    continue
                if _is_dir_link(full_d) or not is_contained_dir(full_d, root):
                    # os.walk does not follow symlinks but does enter Windows junctions; one
                    # pointing back into the root would loop or index files twice.
                    continue
                if not rules.directory_selected(full_d, rel_d):
                    continue
                if git is not None and rel_d in git.unreadable:
                    # As in _walk_error: Git left this subtree out of its file list.
                    raise OSError(
                        f"Project scan could not traverse {full_d}: Git could not open it. "
                        "Make it readable, or add the directory itself to .gitignore"
                    )
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            rel_dir = os.path.relpath(dirpath, root).replace("\\", "/")
            if rel_dir != ".":
                dir_set.add(rel_dir)

            for fname in filenames:
                # Skip Windows reserved device names (nul, con, etc.)
                if os.name == "nt" and fname.split(".")[0].lower() in _WINDOWS_RESERVED:
                    continue
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, root).replace("\\", "/")
                if _is_beacon_root_artifact(rel) or rel == _LEGACY_IDENTITY_FILE:
                    continue
                if git is not None:
                    if rel not in git.files:
                        continue
                elif _matches_gitignore(full, root, gitignore_patterns):
                    continue
                if os.path.islink(full):
                    # In-root or not, a symlink is never indexed or read (counted as omitted).
                    rules.omitted += 1
                    continue
                try:
                    contained = check_contained_regular_file(full, root)
                except OSError as error:
                    # Absence must not authorize pruning: an unexaminable file refuses the scan.
                    raise OSError(f"Project scan could not stat {full}: {error}") from error
                if not contained:
                    # A FIFO/device or a path resolving outside the root: never index or read it.
                    logger.info("Project scan skipped %s: not a regular file inside the root", rel)
                    rules.omitted += 1
                    continue
                if not rules.file_selected(full, rel):
                    continue
                selected = _SELECTED_FILES.get()
                assert selected is not None
                selected[Path(full)] = os.path.getsize(full)
                all_rel_paths.append(rel)

        # Build per-file mtime map + project fingerprint (single walk)
        file_mtimes: dict[str, float] = {}
        fingerprint_lines: list[str] = []
        for rp in sorted(all_rel_paths):
            try:
                mtime = os.path.getmtime(root / rp)
                file_mtimes[rp] = mtime
                fingerprint_lines.append(f"{rp}:{mtime}")
            except OSError as error:
                raise OSError(f"Project scan could not stat {root / rp}: {error}") from error
        # Schema version participates in the fingerprint so a change to eligibility, priority,
        # or cap semantics invalidates stored fingerprints and forces a re-scan. Without it the
        # path+mtime hash is identical and ingest skips as "unchanged", leaving every existing
        # graph permanently truncated under the old rules.
        fingerprint_lines.append(f"__scanner_schema__:{SCANNER_SCHEMA_VERSION}")
        # The variable's cap keeps different files, so a change to it must re-scan an unchanged tree.
        # Only the variable counts: a client's upload limit must leave its fingerprint as a local scan's.
        if _env_file_cap() is not None:
            fingerprint_lines.append(f"__env_max_files__:{max_files}")
        if function_folders:
            fingerprint_lines.append(f"__function_folders__:{','.join(function_folders)}")
        memory.begin(root, all_rel_paths)

        # Classify files into roles
        for rp in all_rel_paths:
            role = _classify_file_role(rp)
            desc = _infer_description(rp, role)
            # For plain Python source files, populate description from module docstring
            if role == "file" and rp.endswith(".py"):
                doc = memory.recall("docstring", rp, lambda rp=rp: _extract_module_docstring(str(root / rp)))
                if doc:
                    desc = doc
            file_entries.append(FileEntry(
                rel_path=rp,
                role=role,
                description=desc,
                file_mtime=file_mtimes.get(rp, 0.0),
            ))

        # Eligibility (step 2/3 of the deny-list; step 1 ran during the walk), then cap.
        files_discovered = len(file_entries)
        file_entries = [f for f in file_entries if is_eligible_file(f.rel_path, f.role)]
        files_eligible = len(file_entries)
        eligible_paths = {f.rel_path for f in file_entries}
        file_entries = _cap_files(file_entries, max_files, project=project_name)
        files_indexed = len(file_entries)

        # Build directory entries
        directories = [DirEntry(rel_path=d, purpose=_infer_dir_purpose(d)) for d in sorted(dir_set)]

        # Detect stack: the root's for the project summary, each directory's for its files (#681)
        stack = _detect_stack(root)
        stack_roots = _detect_stack_roots(root, dir_set)
        _stamp_stacks(root, file_entries, stack_roots)

        # Read description
        description = _read_project_description(root)

        # Parse dependencies
        dependencies = _parse_dependencies(root, stack)

        result = ProjectScanResult(
            name=project_name,
            root_path=str(root),
            stack=stack,
            description=description,
            directories=directories,
            files=file_entries,
            dependencies=dependencies,
            files_discovered=files_discovered,
            files_eligible=files_eligible,
            files_indexed=files_indexed,
            nested_repos=sorted(nested_repos, key=lambda r: r.rel_path),
            omitted_files=rules.omitted_files(len(all_rel_paths)),
            capped_files=sorted(eligible_paths - {f.rel_path for f in file_entries}),
        )

        # Parse imports, test edges, endpoints, cross-project refs
        python_calls = _PyCallResolver(_PyModuleIndex(file_entries, stack_roots))
        result.imports = _analyze_python_imports(
            root, file_entries, stack_roots, result.import_sources_unread, python_calls, memory
        )
        from menhir.infrastructure.polyglot_treesitter import (
            JsModules,
            extract_polyglot_symbols,
            lang_for_path,
            read_polyglot_imports,
        )

        def read(path: Path) -> str:
            try:
                return _read_text_for_scan(path)
            except OSError:
                result.import_sources_unread.append(path.relative_to(root).as_posix())
                raise

        js_modules = JsModules(root, (f.rel_path for f in file_entries), _read_text_for_scan)
        # Maps each non-Python file to its FileImports: scoped name bindings (#1523).
        poly = read_polyglot_imports(root, file_entries, read, js_modules, memory)
        result.files_unfollowed_imports = len(js_modules.unfollowed)
        if poly.edges:
            seen_imp = {(e.source_path, e.target_path) for e in result.imports}
            for e in poly.edges:
                if (e.source_path, e.target_path) not in seen_imp:
                    seen_imp.add((e.source_path, e.target_path))
                    result.imports.append(e)
        from menhir.infrastructure.project_scanner_lean import lean_edges

        lean_symbols: dict[str, list[SymbolEntry]] = {}
        result.imports.extend(lean_edges(
            root, file_entries, _read_text_for_scan, memory, result.import_sources_unread, lean_symbols,
        ))
        if result.stack == "unknown" and any(f.rel_path in {"lakefile.toml", "lakefile.lean"} for f in file_entries):
            result.stack = "lean"
        result.test_edges = _detect_test_edges(file_entries, result.imports)
        result.endpoints = _detect_endpoints(root, file_entries, stack, memory)
        result.cross_project_refs = _detect_cross_project_refs(
            root, file_entries, project_name, result.import_sources_unread, memory
        )

        if fill is not None:
            sizes = _SELECTED_FILES.get() or {}
            filled_folders = clean_function_folders(fill(
                {f.rel_path: sizes.get(root / f.rel_path, 0) for f in result.files if _has_symbols(f.rel_path)},
                function_folders, filled_folders, _users_of_files(result.imports, poly.file_imports),
            ))
        if filled_folders:
            fingerprint_lines.append(f"__filled_folders__:{','.join(filled_folders)}")
        result.scan_fingerprint = hashlib.sha256("\n".join(fingerprint_lines).encode()).hexdigest()

        # Extract symbols from Python and Tier-1 Tree-sitter languages (#1077)
        def read_symbols(path: str) -> tuple[list[SymbolEntry], bool]:
            if path.endswith(".py"):
                return _extract_symbols(str(root / path), path)
            return extract_polyglot_symbols(_read_text_for_scan(root / path), path, lang_for_path(path) or "")

        def extract(fe: FileEntry) -> tuple[list[SymbolEntry], bool]:
            if fe.rel_path.endswith(".lean"):
                return lean_symbols.pop(fe.rel_path, []), False
            try:
                return memory.recall("symbols", fe.rel_path, lambda: read_symbols(fe.rel_path))
            except OSError:
                result.import_sources_unread.append(fe.rel_path)
                return [], False

        result.symbols, without_symbols = _extract_within_budget(
            [f for f in result.files if _has_symbols(f.rel_path)],
            extract, max_symbols, function_folders, filled_folders,
        )
        lean_symbols.clear()
        result.function_folders = function_folders
        result.filled_folders = filled_folders
        result.folders_without_functions = sorted({
            path.partition("/")[0] if "/" in path else "." for path in without_symbols
        })
        result.truncated_symbol_files = sorted(f.rel_path for f in result.files if f.symbols_truncated)
        if without_symbols and not function_folders:
            logger.warning(
                "Symbol cap reached for project=%s: %d files keep imports and test links but "
                "not their functions", project_name, len(without_symbols),
            )

        # Build function-level call graph from extracted symbols
        if any(s.kind in {"function", "method", "class"} for s in result.symbols):
            _link_calls(root, result, without_symbols, python_calls, js_modules, poly, memory)

        result.name_uses = python_calls.name_uses.rows(
            [s for s in result.symbols if s.file_path.endswith(".py")], result.call_edges,
            {f.rel_path for f in result.files if f.role == "test"},
        )
        result.import_sources_unread = sorted(set(result.import_sources_unread))
        if result.import_sources_unread:
            # Callers skip a scan whose fingerprint is stored already. Without this, the scan that can
            # read these files again would look unchanged, and their symbols would stay missing.
            fingerprint_lines += [f"__unread__:{rp}" for rp in result.import_sources_unread]
            result.scan_fingerprint = hashlib.sha256("\n".join(fingerprint_lines).encode()).hexdigest()

        # A file disappearing after traversal is not evidence that it was deleted from the
        # project. Refuse this publication rather than prune from a torn filesystem view.
        for entry in result.files:
            if not (root / entry.rel_path).is_file():
                raise ScanReadError(
                    f"Project scan lost indexed file {root / entry.rel_path}"
                )

        # Read the binding on both sides of every filesystem read above: a commit or edit
        # landing mid-scan means the fingerprint and the commit may not describe one content.
        binding_after = _read_git_binding(root, ignore=_is_beacon_root_artifact)
        if binding_after is not None:
            commit, repository, dirty = binding_after
            result.indexed_commit = commit
            result.indexed_repository = repository
            result.indexed_dirty = dirty or binding_before != binding_after
        memory.finish()
        return result


def _call_targets(
    symbols: list[SymbolEntry],
) -> tuple[dict[tuple[str, str, str], str], dict[tuple[str, str], str], dict[tuple[str, str, str], str]]:
    """Graph paths by name: Python symbols, then other languages' functions and their methods."""
    python: dict[tuple[str, str, str], str] = {}
    functions: dict[tuple[str, str], str] = {}
    methods: dict[tuple[str, str, str], str] = {}
    for sym in symbols:
        path = _sym_path(sym)
        if sym.file_path.endswith(".py"):
            python[(sym.file_path, sym.parent, sym.name)] = path
        elif sym.kind == "function":
            functions[(sym.file_path, sym.name)] = path
        elif sym.kind == "method":
            methods[(sym.file_path, sym.parent, sym.name)] = path
    return python, functions, methods


def _link_calls(
    root: Path,
    result: ProjectScanResult,
    without_symbols: set[str],
    python_calls: _PyCallResolver,
    js_modules: JsModules,
    poly: PolyglotImports,
    memory: ScanMemory,
) -> None:
    """Add the function-level call links of every file whose functions are kept."""
    from menhir.infrastructure.polyglot_treesitter import (
        build_symbol_index,
        extract_polyglot_call_edges,
        lang_for_path,
    )
    from menhir.infrastructure.scan_memory_links import RememberedLinks

    python_symbols, tl_lookup, method_lookup = _call_targets(result.symbols)
    python_links = RememberedPythonLinks(memory, python_calls, python_symbols, without_symbols)
    links = RememberedLinks(
        memory,
        build_symbol_index(tl_lookup, method_lookup, poly.file_imports, result.symbols, without_symbols),
        js_modules, result.symbols, poly.rebound,
    )
    imports_by_src: dict[str, set[str]] = {}
    for imp_edge in result.imports:
        imports_by_src.setdefault(imp_edge.source_path, set()).add(imp_edge.target_path)

    def link(path: str, lang: str) -> list[CallEdge]:
        return extract_polyglot_call_edges(
            _read_text_for_scan(root / path), path, lang, poly.file_imports.get(path), tl_lookup, method_lookup,
            js_modules, imported_files=imports_by_src.get(path), symbol_index=links.index,
        )

    for fe in result.files:
        path = fe.rel_path
        if path in without_symbols:
            continue  # its callers have no node to hang an edge on
        try:
            if path.endswith(".py"):
                result.call_edges.extend(python_links.of(root, path))
            elif lang := lang_for_path(path):
                result.call_edges.extend(
                    links.of(path, imports_by_src.get(path), lambda path=path, lang=lang: link(path, lang))
                )
        except OSError:
            result.import_sources_unread.append(path)
