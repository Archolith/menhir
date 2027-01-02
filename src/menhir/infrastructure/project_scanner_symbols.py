"""Eligibility helpers and symbol extraction.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import ast
import copy
import os
import posixpath
from collections.abc import Callable, Collection, Iterable, Sequence

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_scanner_core import (
    logger,
    _read_text_for_scan,
    _getsize_for_scan,
    FileEntry,
    SymbolEntry,
    _MAX_FILE_BYTES,
    _MANIFEST_PATTERN,
    _DOC_EXTENSIONS,
    _BINARY_EXTENSIONS,
    _DATA_EXTENSIONS,
    _STACK_SIGNALS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_CODE_EXTENSIONS = {".py", ".java", ".kt", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".c", ".cpp", ".h"}


def _is_nested_repo(dir_path: str) -> bool:
    """True when *dir_path* is its own git repository, and therefore a scan boundary.

    A repository is the unit of ingestion: each one is its own project with its own name,
    fingerprint, and graph entities. Descending into a nested repo indexes another project's
    files under the parent's name, duplicating every entity and letting an umbrella directory
    dwarf the real projects inside it -- the `archolith` umbrella walked 10,367 files across
    11 nested repos and truncated at the cap, while each of those repos is ingested properly
    on its own.

    `.git` may be a directory or, in worktrees and submodules, a file -- `exists` covers both.
    Both are boundaries: a worktree holds a second checkout of a repo already ingested under
    its own name, so descending into one duplicates that repo's files under the parent. See
    `_is_independent_clone` for which boundaries additionally count as containment.

    The scan root itself is never tested here, so scanning a repo directly still works.
    """
    return os.path.exists(os.path.join(dir_path, ".git"))


def _is_independent_clone(dir_path: str) -> bool:
    """True when *dir_path* is a repository in its own right, not a worktree of another.

    An independently cloned repo has `.git` as a DIRECTORY. A git worktree (and a submodule)
    carries a `.git` FILE holding a `gitdir:` pointer back into another repo. Both are scan
    boundaries, but only the clone is a distinct project worth a CONTAINS_REPO edge: a worktree
    is a transient, branch-scoped checkout of a repo the graph already has, and recording it
    would attach short-lived directories to the umbrella that disappear without warning.

    Live check across the four umbrellas: 48 independent clones, one worktree
    (`projects/yawn/yawn.rip-market-confidence`).
    """
    return os.path.isdir(os.path.join(dir_path, ".git"))


def is_eligible_file(rel_path: str, role: str) -> bool:
    """Decide whether a discovered file belongs in the structure graph.

    An ordered precedence, first match wins. A flat extension list cannot express this,
    because a file's extension does not determine its structural meaning: `CLAUDE.md` is a
    config, `requirements.txt` is a dependency manifest the scanner parses, and `uv.lock` is a
    lockfile -- all three would be lost to a naive `.md`/`.txt`/`.lock` rule.

    Step 1 (cache/artifact directories) is handled during the walk, not here.
    """
    name = rel_path.rsplit("/", 1)[-1]

    # Step 2 -- preserve structural manifests and anything already classified structural.
    if role in ("config", "entrypoint"):
        return True
    if _MANIFEST_PATTERN.match(name):
        return True

    # Step 2b -- A0: the bounded agent-orientation doc set is structural evidence
    # (Beacon v2 design); other markdown remains excluded documentation.
    if role == "document":
        return True

    # Step 3 -- exclude documentation and binaries by extension.
    ext = os.path.splitext(name)[1].lower()
    if ext in _DOC_EXTENSIONS or ext in _BINARY_EXTENSIONS:
        return False

    return True


_STACK_MANIFESTS = frozenset(name for name, _stack in _STACK_SIGNALS)


def _is_data_file(f: FileEntry) -> bool:
    """True for a data file or fixture; root config and dependency manifests are not data."""
    name = f.rel_path.rsplit("/", 1)[-1]
    return (
        f.role in ("file", "test")
        and os.path.splitext(name)[1].lower() in _DATA_EXTENSIONS
        and name not in _STACK_MANIFESTS
        and not _MANIFEST_PATTERN.match(name)
    )


def _cap_order(f: FileEntry) -> tuple[int, int, str]:
    """Which files a cap keeps first: by role, then shallow paths, then name."""
    role_priority = {"entrypoint": 0, "file": 1, "config": 2, "test": 3}
    priority = 5 if _is_data_file(f) else role_priority.get(f.role, 4)
    return (priority, f.rel_path.count("/"), f.rel_path)


def _cap_files(files: list[FileEntry], limit: int, *, project: str = "") -> list[FileEntry]:
    """Cap the file list, retaining source ahead of tests and tests ahead of data files.

    Eligibility filtering has already removed documentation and binaries, so every file
    reaching here is structural -- there is no `is_code` term, which previously demoted any
    language absent from `_CODE_EXTENSIONS` (SQL, Vue, Svelte, C#, Ruby, PHP) below tests.

    When the cap binds, data files go first: nothing imports them, so losing one costs no edge.
    Tests are then dropped before source and TESTS edges degrade. That is deliberate and still
    strictly better than the inverse: retaining a test whose target was dropped yields an orphan
    that consumes budget and can never be linked. A binding cap is reported via `partial_index`
    rather than hidden.
    """
    if len(files) <= limit:
        return files

    files.sort(key=_cap_order)
    kept, dropped = files[:limit], files[limit:]
    logger.warning(
        "Structure scan truncated for project=%s: %d eligible, %d indexed, %d dropped "
        "(first dropped: %s). Consumers will report partial_index.",
        project or "<unknown>", len(files), len(kept), len(dropped),
        dropped[0].rel_path if dropped else "-",
    )
    return kept


# ---------------------------------------------------------------------------
# Symbol extraction
# ---------------------------------------------------------------------------


def clean_function_folders(folders: Iterable[str]) -> list[str]:
    """*folders* as sorted paths from the project root, without one that lies in another. "." is the root.

    Raises ValueError for a path that cannot lie in the project.
    """
    cleaned: set[str] = set()
    for folder in folders:
        text = str(folder).strip().replace("\\", "/")
        path = posixpath.normpath(text)
        if not text or path.startswith(("/", "..")) or ":" in path:
            raise ValueError(f"function_folders takes folders inside the project, such as src/core, not {folder!r}")
        cleaned.add(path)
    return sorted(path for path in cleaned if not any(_lies_in(path, other) for other in cleaned - {path}))


def _lies_in(path: str, folder: str) -> bool:
    return folder == "." or path == folder or path.startswith(f"{folder}/")


def lies_in_any(path: str, folders: Collection[str]) -> bool:
    """As `_lies_in` for each of *folders*, a set, whose size does not matter here."""
    if "." in folders:
        return True
    while path:
        if path in folders:
            return True
        path = path.rpartition("/")[0]
    return False


def _extract_within_budget(
    files: list[FileEntry],
    extract: Callable[[FileEntry], tuple[list[SymbolEntry], bool]],
    limit: int,
    folders: Sequence[str] = (),
    filled: Sequence[str] = (),
) -> tuple[list[SymbolEntry], set[str]]:
    """Symbols of *files* up to *limit*, source before tests, plus the paths left out.

    The order is the file cap's (`_cap_order`), so a project that was over the old file cap keeps the
    functions it already had.

    A file is taken whole or not at all. The first one that does not fit ends the extraction, and
    every file without its symbols is marked `symbols_truncated`, as one over the per-file cap is.

    With *folders*, the files in them keep all their symbols, whatever the *limit*, and no other file does.
    Files in the *filled* folders keep all their symbols too, and do not count towards the *limit*. So a
    folder that is filled only ever adds symbols.
    """
    whole = {*folders, *filled}
    found: dict[str, list[SymbolEntry]] = {}
    left_out: set[str] = set()
    total = 0
    for entry in sorted(files, key=_cap_order):
        keeps_all = lies_in_any(entry.rel_path, whole)
        if keeps_all or not (folders or left_out):
            symbols, entry.symbols_truncated = extract(entry)
            if keeps_all or total + len(symbols) <= limit:
                found[entry.rel_path] = symbols
                total += 0 if keeps_all else len(symbols)
                continue
        entry.symbols_truncated = True
        left_out.add(entry.rel_path)
    return [symbol for f in files for symbol in found.get(f.rel_path, [])], left_out


# Stop between top-level declarations so a class keeps all its methods.
_SYMBOL_PER_FILE_CAP = 256


def _sym_path(sym: SymbolEntry) -> str:
    """Compute the fully qualified structure_path for a symbol.

    Delegates to the shared `domain.utils.symbol_structure_path` (SSOT-12) so
    this and `structure_queries._symbol_path` can never independently drift.
    """
    return symbol_structure_path(sym.file_path, sym.name, sym.parent)


def _extract_module_docstring(abs_path: str) -> str:
    """Extract the module-level docstring or first block comment from a Python file."""
    try:
        if _getsize_for_scan(abs_path) > _MAX_FILE_BYTES:
            return ""
        source = _read_text_for_scan(abs_path)
    except OSError:
        return ""
    try:
        tree = ast.parse(source)
        if (
            tree.body
            and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)
        ):
            doc = tree.body[0].value.value
            first_line = doc.splitlines()[0].strip() if doc else ""
            return first_line[:200] if first_line else ""
    except SyntaxError:
        pass
    # Fall back to leading # comment
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()[:200]
        break
    return ""


def _report_omissions(nodes: list[ast.stmt], rel_path: str, indexed: int) -> bool:
    """Count eligible definitions without building signatures for omitted rows."""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    count = 0
    for node in nodes:
        if isinstance(node, functions):
            count += 1
        elif isinstance(node, ast.ClassDef):
            count += 1 + sum(isinstance(item, functions) for item in node.body)
    if count:
        logger.warning(
            "Python symbol limit for %s: indexed %d of %d definitions, omitted %d",
            rel_path, indexed, indexed + count, count,
        )
    return bool(count)


def _extract_symbols(abs_path: str, rel_path: str) -> tuple[list[SymbolEntry], bool]:
    """Extract function/class/method symbols from a Python file via stdlib ast.

    Returns (symbols, truncated) where truncated means the cap omitted definitions.
    Skips files >2 MB or >10k lines (generated code, data files) and files with syntax errors.
    Raises OSError for a file that cannot be read.
    """
    if _getsize_for_scan(abs_path) > _MAX_FILE_BYTES:
        logger.debug("Skipping symbol extraction for oversized file: %s", rel_path)
        return [], False
    source = _read_text_for_scan(abs_path)

    if source.count("\n") > 10_000:
        logger.debug("Skipping symbol extraction for large file: %s", rel_path)
        return [], False

    try:
        tree = ast.parse(source)
    except SyntaxError:
        logger.debug("Skipping symbol extraction for unparseable file: %s", rel_path)
        return [], False

    symbols: list[SymbolEntry] = []

    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(_make_symbol(node, rel_path, parent=""))
        elif isinstance(node, ast.ClassDef):
            doc = ast.get_docstring(node) or ""
            symbols.append(SymbolEntry(
                file_path=rel_path,
                name=node.name,
                kind="class",
                line_no=node.lineno,
                signature=f"class {node.name}",
                docstring=doc.splitlines()[0][:120] if doc else "",
                parent="",
            ))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(_make_symbol(item, rel_path, parent=node.name))
        if len(symbols) >= _SYMBOL_PER_FILE_CAP:
            return symbols, _report_omissions(tree.body[index + 1:], rel_path, len(symbols))
    return symbols, False


def _make_symbol(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
    parent: str,
) -> SymbolEntry:
    sig = _build_signature(node)
    doc = ast.get_docstring(node) or ""
    decorator = _detect_decorator(node)
    return SymbolEntry(
        file_path=rel_path,
        name=node.name,
        kind="method" if parent else "function",
        line_no=node.lineno,
        signature=sig,
        docstring=doc.splitlines()[0][:120] if doc else "",
        parent=parent,
        decorator=decorator,
    )


class _ElideTextLiterals(ast.NodeTransformer):
    """Replace string, bytes and f-string literals with ``...``."""

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, (str, bytes)):
            return ast.copy_location(ast.Constant(value=...), node)
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        return ast.copy_location(ast.Constant(value=...), node)


def _signature_args(args: ast.arguments) -> ast.arguments:
    """Copy *args* with text literals in default values elided.

    Signatures are stored in the structure graph and returned to every caller, and a default
    such as ``password: str = "..."`` is a common place for a hard-coded credential that no
    detector recognises. Annotations are left alone, so forward-reference types still read.
    """
    copied = copy.deepcopy(args)
    elide = _ElideTextLiterals()
    copied.defaults = [elide.visit(d) for d in copied.defaults]
    copied.kw_defaults = [None if d is None else elide.visit(d) for d in copied.kw_defaults]
    return copied


def _build_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(_signature_args(node.args))
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        return f"{prefix} {node.name}({args}){ret}"
    except Exception:
        return f"def {node.name}(...)"


def _detect_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    for dec in node.decorator_list:
        name = ast.unparse(dec).split("(")[0]
        if name in ("property", "classmethod", "staticmethod"):
            return name
    return ""
