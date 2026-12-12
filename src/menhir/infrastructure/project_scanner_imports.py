"""Python import parsing and module-index resolution.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from menhir.infrastructure.project_scanner_core import (
    _read_text_for_scan,
    FileEntry,
    ImportEdge,
)
from menhir.infrastructure.project_scanner_dependencies import (
    StackRoot,
    _detect_stack_roots,
)


# ---------------------------------------------------------------------------
# Import parsing
# ---------------------------------------------------------------------------

#: One import statement: (module, [(name, asname)], level). `import a.b as c` is ("a.b", [], 0).
_PyImport = tuple[str, list[tuple[str, str]], int]

_FROM_RE = re.compile(r"^from\s+(\.*)([\w.]*)\s+import\s+(.+)$")
_IMPORT_RE = re.compile(r"^import\s+(.+)$")


def _python_imports(text: str) -> list[_PyImport]:
    """Every import statement in *text*, read with `ast` (#681).

    A file `ast` cannot parse (a syntax error, Python 2) falls back to the old line match, so a
    broken file still contributes what it can rather than nothing.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return _python_imports_by_line(text)
    found: list[_PyImport] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, [], 0))
        elif isinstance(node, ast.ImportFrom):
            names = [(a.name, a.asname or a.name) for a in node.names]
            found.append((node.module or "", names, node.level or 0))
    return found


def _python_imports_by_line(text: str) -> list[_PyImport]:
    # One logical line per statement: a parenthesised `from . import (a, b)` spread over lines,
    # and backslash-continued lines, would otherwise show only their first physical line.
    text = text.replace("\\\n", " ")
    text = re.sub(r"\(([^()]*)\)", lambda m: "(" + m.group(1).replace("\n", " ") + ")", text)
    found: list[_PyImport] = []
    for line in text.splitlines():
        stripped = line.strip()
        m = _FROM_RE.match(stripped)
        if m:
            names: list[tuple[str, str]] = []
            for part in m.group(3).strip().rstrip("\\").strip("()").split(","):
                part = part.strip()
                original, _, local = part.partition(" as ")
                original, local = original.strip(), (local.strip() or original.strip())
                if original.isidentifier() and local.isidentifier():
                    names.append((original, local))
            found.append((m.group(2), names, len(m.group(1))))
            continue
        m = _IMPORT_RE.match(stripped)
        if m:
            for part in m.group(1).split(","):
                mod = part.strip().split(" as ")[0].strip()
                if re.fullmatch(r"[\w.]+", mod):
                    found.append((mod, [], 0))
    return found


def _module_names(rel_path: str, py_roots: list[str]) -> list[tuple[str, str]]:
    """(dotted name, scope) pairs a `.py` file can be imported as.

    Relative to the repository root and to its `src/` (scope "", visible everywhere, as
    before), and to every Python stack root above it and that root's `src/` -- so
    `packages/x/src/pkg/mod.py` is also `pkg.mod`. A name earned from a sub-project root is
    scoped to importers inside that root: from anywhere else, `import logging` is the stdlib,
    not `packages/x/src/logging.py`.
    """
    stem = rel_path[:-3]
    bases: dict[str, str] = {"": "", "src/": ""}
    for py_root in py_roots:
        if py_root == ".":
            continue
        prefix = py_root + "/"
        if not stem.startswith(prefix):
            continue
        bases.setdefault(prefix, py_root)
        bases.setdefault(prefix + "src/", py_root)
    names: list[tuple[str, str]] = []
    for base, scope in sorted(bases.items()):
        if not stem.startswith(base):
            continue
        dotted = stem[len(base):].replace("/", ".")
        if not dotted or dotted == "__init__":
            continue
        if dotted.endswith(".__init__"):
            names.append((dotted[: -len(".__init__")], scope))
        names.append((dotted, scope))
    return names


class _PyModuleIndex:
    """Dotted module name -> candidate files, plus a path set for relative resolution."""

    def __init__(self, files: list[FileEntry], roots: dict[str, list[StackRoot]]) -> None:
        py_roots = sorted(r.rel_dir for rs in roots.values() for r in rs if r.stack == "python")
        self.paths = {f.rel_path for f in files if f.rel_path.endswith(".py")}
        self.modules: dict[str, list[tuple[str, str]]] = {}
        for rel_path in sorted(self.paths):
            for name, scope in _module_names(rel_path, py_roots):
                bucket = self.modules.setdefault(name, [])
                if (rel_path, scope) not in bucket:
                    bucket.append((rel_path, scope))

    def exact(self, module: str, importer: str) -> str | None:
        candidates = sorted(
            {
                path
                for path, scope in self.modules.get(module, ())
                if not scope or importer.startswith(scope + "/")
            }
        )
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        # A name defined in two sub-projects: the copy nearest the importer is the one it gets.
        return max(candidates, key=lambda c: (_shared_dir_depth(c, importer), -len(c), c))

    def absolute(self, module: str, importer: str) -> str | None:
        """Exact match, else the longest importable prefix (an attribute of a package)."""
        parts = module.split(".")
        for i in range(len(parts), 0, -1):
            hit = self.exact(".".join(parts[:i]), importer)
            if hit:
                return hit
        return None

    def relative_base(self, importer: str, level: int, module: str) -> str | None:
        """Directory (no trailing slash, "" for root) a relative import's module names."""
        parts = importer.split("/")[:-1]
        up = level - 1
        if up >= len(parts):  # past the top-level package: Python refuses this import too
            return None
        base = parts[: len(parts) - up] if up else parts
        if module:
            base = base + module.split(".")
        return "/".join(base)

    def file_at(self, dotted_dir: str) -> str | None:
        """The module file for a slash path: `<p>.py`, else `<p>/__init__.py`."""
        if not dotted_dir:
            return "__init__.py" if "__init__.py" in self.paths else None
        for candidate in (f"{dotted_dir}.py", f"{dotted_dir}/__init__.py"):
            if candidate in self.paths:
                return candidate
        return None


def _shared_dir_depth(a: str, b: str) -> int:
    depth = 0
    for x, y in zip(a.split("/")[:-1], b.split("/")[:-1], strict=False):
        if x != y:
            break
        depth += 1
    return depth


def _resolve_python_import(
    imp: _PyImport, importer: str, index: _PyModuleIndex
) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """Files one import statement links to, and the local names it binds to a module's members.

    `from pkg import sub` links to `pkg/sub.py` when `sub` is a module and to `pkg` otherwise;
    a relative import resolves against the importing file's own package.
    """
    module, names, level = imp
    targets: set[str] = set()
    bound: dict[str, tuple[str, str]] = {}
    if level:
        base = index.relative_base(importer, level, module)
        if base is None:
            return targets, bound
        owner = index.file_at(base)
        for original, local in names:
            sub = index.file_at(f"{base}/{original}" if base else original)
            if sub and original != "*":
                targets.add(sub)
                # `from .sub import mod` runs sub/__init__.py first; `from . import mod` is
                # inside a package that is already initialised, so it adds nothing.
                if module and owner and owner.endswith("__init__.py"):
                    targets.add(owner)
            elif owner:
                targets.add(owner)
                bound[local] = (owner, original)
        if not names and owner:
            targets.add(owner)
    elif names:
        owner = index.absolute(module, importer)
        package_init = index.exact(module, importer)
        for original, local in names:
            sub = index.exact(f"{module}.{original}", importer) if original != "*" else None
            if sub:
                targets.add(sub)
                # Importing a submodule executes its package's __init__.py first.
                if package_init and package_init.endswith("__init__.py"):
                    targets.add(package_init)
            elif owner:
                targets.add(owner)
                bound[local] = (owner, original)
    else:
        target = index.absolute(module, importer)
        if target:
            targets.add(target)
    targets.discard(importer)
    bound = {k: v for k, v in bound.items() if v[0] != importer}
    return targets, bound


def _analyze_python_imports(
    root: Path,
    files: list[FileEntry],
    roots: dict[str, list[StackRoot]] | None = None,
    unread: list[str] | None = None,
) -> tuple[list[ImportEdge], dict[str, dict[str, tuple[str, str]]]]:
    """IMPORTS edges and the CALLS name map from one `ast` read of every `.py` file.

    Runs on every Python file whatever the root stack (#681): a monorepo with no root signal
    still has Python in it.
    """
    if roots is None:
        roots = _detect_stack_roots(root, {os.path.dirname(f.rel_path) or "." for f in files})
    index = _PyModuleIndex(files, roots)
    edges: list[ImportEdge] = []
    seen: set[tuple[str, str]] = set()
    name_maps: dict[str, dict[str, tuple[str, str]]] = {}
    for f in files:
        if not f.rel_path.endswith(".py") or f.role == "config":
            continue
        full_path = root / f.rel_path
        try:
            if not full_path.is_file():
                raise FileNotFoundError(full_path)
            text = _read_text_for_scan(full_path)
        except OSError:
            # An editor's atomic save can make the file vanish for an instant. Absence of its
            # edges then says nothing; record it so the writer leaves its stored edges alone.
            if unread is not None:
                unread.append(f.rel_path)
            continue
        name_map: dict[str, tuple[str, str]] = {}
        for imp in _python_imports(text):
            targets, bound = _resolve_python_import(imp, f.rel_path, index)
            for target in sorted(targets):
                if (f.rel_path, target) not in seen:
                    seen.add((f.rel_path, target))
                    edges.append(ImportEdge(source_path=f.rel_path, target_path=target))
            name_map.update(bound)
        if name_map:
            name_maps[f.rel_path] = name_map
    return edges, name_maps


def _parse_imports(root: Path, files: list[FileEntry], stack: str = "") -> list[ImportEdge]:
    """Python IMPORTS edges. *stack* is ignored: the stack is decided per directory (#681)."""
    return _analyze_python_imports(root, files)[0]
