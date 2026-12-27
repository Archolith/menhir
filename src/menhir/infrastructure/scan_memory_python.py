"""Which remembered call links of Python files still hold.

A Python call is followed through the definitions of other files: a re-export, a base class, the type of
an attribute. Every file that takes part is one the caller's file reaches through imports. So a file's
links hold while neither the file nor any file it reaches gives others something new: its definitions
and types, its functions, or what its imports mean. The text of a function counts only where it gives an
attribute of `self` its type.
"""

from __future__ import annotations

import posixpath
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from menhir.infrastructure.project_scanner_calls import _PyCallResolver
from menhir.infrastructure.project_scanner_core import CallEdge
from menhir.infrastructure.project_scanner_imports import _PyImport, _PyModuleIndex
from menhir.infrastructure.project_scanner_name_uses import LinkedUses
from menhir.infrastructure.scan_memory import ScanMemory, digest, reach, reversed_links

_Symbols = dict[tuple[str, str, str], str]


class _Links(NamedTuple):
    edges: list[tuple[str, str]]
    unmatched: Counter[str]
    own: Counter[str]


class RememberedPythonLinks:
    """The call links of the project's Python files, taken from *memory* where they still hold."""

    def __init__(self, memory: ScanMemory, calls: _PyCallResolver, symbols: _Symbols, left_out: set[str]) -> None:
        self._memory = memory
        self._calls = calls
        self._symbols = symbols
        self._stale = self._find_stale() if memory.active else set()
        memory.forget("python links", (path for path in left_out if path.endswith(".py")))

    def of(self, root: Path, path: str) -> list[CallEdge]:
        for links in () if path in self._stale else self._memory.remembered("python links", path):
            self._calls.name_uses.add_linked(LinkedUses(links.unmatched, links.own))
            return [CallEdge(caller, callee) for caller, callee in links.edges]
        edges = self._calls.edges(root / path, path, self._symbols)
        uses = self._calls.linked_uses()
        self._memory.keep("python links", path, _Links(
            [(e.caller_path, e.callee_path) for e in edges], uses.unmatched, uses.own
        ))
        return edges

    def _find_stale(self) -> set[str]:
        """Files that reach one whose definitions, functions or imports mean something new."""
        defines: dict[str, list[tuple[str, str]]] = {}
        for path, parent, name in self._symbols:
            defines.setdefault(path, []).append((parent, name))
        beside = _submodules(self._calls.index.paths)
        reached: dict[str, list[str]] = {}
        changed: set[str] = set()
        for path, imports in self._calls.imports.items():
            answers = [*_answers(path, imports, self._calls.index), *beside.get(path, ())]
            reached[path] = [answer for answer in answers if answer]
            facts = self._memory.recall("python face", path, lambda path=path: digest(self._calls.facts_of(path)))
            gives = (facts, digest(sorted(defines.get(path, ()))), digest(answers))
            if self._memory.remembered("python gives", path) != [gives]:
                if self._memory.before("python gives", path) != [gives]:
                    changed.add(path)
                self._memory.keep("python gives", path, gives)
        importers = reversed_links(iter(reached.items()))
        return reach(changed, lambda path: importers.get(path, ()))


def _submodules(paths: Iterable[str]) -> dict[str, list[str]]:
    """The modules of each package: `pkg.sub` can name one that nothing in `pkg/__init__.py` mentions."""
    found: dict[str, list[str]] = {}
    for path in sorted(paths):
        folder, name = posixpath.split(path)
        if name == "__init__.py":
            folder = posixpath.dirname(folder)
        package = f"{folder}/__init__.py" if folder else "__init__.py"
        if package != path:
            found.setdefault(package, []).append(path)
    return found


def _answers(path: str, imports: list[_PyImport], index: _PyModuleIndex) -> list[str | None]:
    """Every file an import of *path* may lead the call resolver to, and None for each it does not find."""
    found: list[str | None] = []
    for module, names, level in imports:
        if level:
            base = index.relative_base(path, level, module)
            if base is None:
                continue
            found.append(index.file_at(base))
            found += [index.file_at(f"{base}/{name}" if base else name) for name, _local in names]
        elif names:
            found.append(index.exact(module, path))
            found += [index.exact(f"{module}.{name}", path) for name, _local in names]
        else:
            parts = module.split(".")
            found += [index.exact(".".join(parts[:end]), path) for end in range(1, len(parts) + 1)]
    return found
