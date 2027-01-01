"""Lean 4 header imports, without evaluating Lake files or loading compiler plugins.

Grammar reference: Lean 4.34.1, Lean/Elab/ParseImportsFast.lean. Only explicit
imports have source locations here. Implicit Init and external packages are omitted.
"""
from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from itertools import batched
from collections.abc import Callable, Iterator
from pathlib import Path

from menhir.infrastructure.project_scanner_core import FileEntry, ImportEdge, SymbolEntry
from menhir.infrastructure.project_scanner_lean_symbols import declarations
from menhir.infrastructure.scan_memory import ScanMemory

_SPACE = re.compile(r"\s+|--[^\n]*")
_COMMENT = re.compile(r"/-|-/")
_PART = re.compile(r"«[^»]+»|[^\W\d][\w'\u2080-\u2089\u0300-\u036f]*")
_LAKE = {"lakefile.lean", "lakefile.toml"}


def _tokens(text: str) -> Iterator[str]:
    pos = int(text.startswith("\ufeff"))
    while pos < len(text):
        skip = _SPACE.match(text, pos)
        if skip:
            pos = skip.end()
        elif text.startswith("/-", pos):
            depth = 1
            for mark in _COMMENT.finditer(text, pos + 2):
                depth += 1 if mark[0] == "/-" else -1
                if not depth:
                    pos = mark.end()
                    break
            else:
                raise ValueError("unclosed Lean header comment")
        else:
            start = pos
            while True:
                part = _PART.match(text, pos)
                if not part:
                    if pos != start:
                        raise ValueError("incomplete Lean module name")
                    return
                pos = part.end()
                if not text.startswith(".", pos):
                    break
                pos += 1
            yield text[start:pos]


def lean_imports(text: str) -> list[str]:
    """Return relative module paths, stopping at the first non-header command."""
    tokens = _tokens(text)
    token = next(tokens, None)
    module = token == "module"
    if module:
        token = next(tokens, None)
    if token == "prelude":
        token = next(tokens, None)
    paths: list[str] = []
    while token:
        if module and token == "public":
            token = next(tokens, None)
        if module and token == "meta":
            token = next(tokens, None)
        if token != "import":
            break
        name = next(tokens, None)
        if module and name == "all":
            name = next(tokens, None)
        if not name or name == "import":
            raise ValueError("missing Lean module name")
        parts = [m[0].removeprefix("«").removesuffix("»") for m in _PART.finditer(name)]
        if any("/" in p or "\\" in p or p in {".", ".."} for p in parts):
            raise ValueError("invalid Lean module path")
        paths.append("/".join(parts) + ".lean")
        token = next(tokens, None)
    return paths


def _reader_count() -> int:
    """Bound both open files and thread count, allowing serial diagnostics."""
    try:
        return max(1, min(8, int(os.getenv("MENHIR_LEAN_READERS", "4"))))
    except ValueError:
        return 4


def _outline(path: str, text: str) -> tuple[list[str], list[SymbolEntry]]:
    return lean_imports(text), list(declarations(path, text))


def lean_edges(
    root: Path, files: list[FileEntry], read: Callable[[Path], str],
    memory: ScanMemory, unread: list[str], symbols: dict[str, list[SymbolEntry]],
) -> Iterator[ImportEdge]:
    """Resolve cached names against this scan's selected files, never arbitrary paths."""
    paths = {f.rel_path for f in files if f.rel_path.endswith(".lean")}
    if not paths:
        return
    roots = {f.rel_path.rpartition("/")[0] for f in files if f.rel_path.rpartition("/")[2] in _LAKE}

    def package(path: str) -> str:
        parent = path.rpartition("/")[0]
        while parent and parent not in roots:
            parent = parent.rpartition("/")[0]
        return parent + "/" if parent else ""

    # Only file I/O runs off-thread. Carry the read fence into every worker.
    # Cache access, error handling, parsing and output ordering stay on the scanner thread.
    workers = _reader_count()
    selected = (f.rel_path for f in files if f.rel_path in paths)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lean-read") as pool:
        for batch in batched(selected, workers * 2):
            cached = {path: memory.remembered("lean_outline_v2", path) for path in batch}
            reads = {
                path: pool.submit(copy_context().run, read, root / path)
                for path in batch if not cached[path] and workers > 1
            }
            for path in batch:
                if cached[path]:
                    modules, entries = cached[path][0]
                else:
                    try:
                        text = reads[path].result() if workers > 1 else read(root / path)
                        modules, entries = _outline(path, text)
                    except (OSError, ValueError):
                        unread.append(path)
                        continue
                    memory.keep("lean_outline_v2", path, (modules, entries))
                symbols[path] = entries
                prefix = package(path)
                for module in dict.fromkeys(modules):
                    target = prefix + module
                    if target != path and target in paths and package(target) == prefix:
                        yield ImportEdge(source_path=path, target_path=target)
