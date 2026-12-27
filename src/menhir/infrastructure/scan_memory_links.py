"""Which remembered call links of non-Python files still hold.

A call link rests on the calling file and on what the resolver looked up in other files. While a file is
linked, every such lookup is noted as a key, found or not: `f:` a file's functions, classes and imports,
`c:` a C function name, `p:` and `j:` a package, `i:` the headers a file reaches, `m:` a JavaScript
module. The next scan compares what each file it read again gives other files with what it gave before.
That names the keys that changed, and only files whose links rest on one of them are linked again.

An edit inside a function changes no key, so it costs reading one file.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Generic, NamedTuple, TypeVar

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports
from menhir.infrastructure.polyglot_treesitter_c_linkage import CLinkage
from menhir.infrastructure.polyglot_treesitter_core import _C_CPP_LANGS, _JVM_LANGS, _TS_JS_LANGS, lang_for_path
from menhir.infrastructure.polyglot_treesitter_js import JsModules
from menhir.infrastructure.polyglot_treesitter_resolve import PolyglotSymbolIndex, build_symbol_index
from menhir.infrastructure.project_scanner_core import CallEdge, SymbolEntry
from menhir.infrastructure.scan_memory import ScanMemory, digest, reach, reversed_links

__all__ = ["RememberedLinks", "build_symbol_index"]

_Key = TypeVar("_Key", bound=Hashable)
_Found = TypeVar("_Found")
#: Words of a signature that decide who may call a function, or what a class is.
_MODIFIERS = frozenset({"static", "private", "enum"})


def _package_key(key: tuple[str, ...]) -> str:
    return "p:" + "\0".join(key)


class _Watched(Mapping[_Key, _Found], Generic[_Key, _Found]):
    """A table that notes each key it is asked for."""

    def __init__(self, table: Mapping[_Key, _Found], name: Callable[[_Key], str], seen: set[str]) -> None:
        self._table = table
        self._name = name
        self._seen = seen

    def __getitem__(self, key: _Key) -> _Found:
        self._seen.add(self._name(key))
        return self._table[key]

    def get(self, key: _Key, default: _Found | None = None) -> _Found | None:
        self._seen.add(self._name(key))
        return self._table.get(key, default)

    def __contains__(self, key: object) -> bool:
        self._seen.add(self._name(key))
        return key in self._table

    def __iter__(self) -> Iterator[_Key]:
        return iter(self._table)

    def __len__(self) -> int:
        return len(self._table)


@dataclass(frozen=True)
class _WatchedLinkage(CLinkage):
    seen: set[str] = field(default_factory=set)

    def included_by(self, file: str) -> set[str]:
        self.seen.add(f"i:{file}")
        return super().included_by(file)

    def file_of(self, name: str, caller: str, included: set[str]) -> tuple[bool, str]:
        self.seen.add(f"c:{name}")
        return super().file_of(name, caller, included)


def _watched(index: PolyglotSymbolIndex, seen: set[str]) -> PolyglotSymbolIndex:
    def of_file(path: str) -> str:
        return f"f:{path}"

    linkage = index.c_linkage
    return replace(
        index,
        **{
            name: _Watched(getattr(index, name), of_file, seen)
            for name in (
                "functions", "methods", "methods_by_name", "static_functions", "private_functions",
                "file_imports", "jvm_declared", "rust_enums", "classes",
            )
        },
        unindexed_files=_Watched(dict.fromkeys(index.unindexed_files), of_file, seen),
        package_functions=_Watched(index.package_functions, _package_key, seen),
        package_files=_Watched(index.package_files, _package_key, seen),
        jvm_types=_Watched(index.jvm_types, lambda package: f"j:{package}", seen),
        c_linkage=_WatchedLinkage(
            linkage.declared, linkage.defined, linkage.external, linkage.includes, seen
        ),
    )


class _Gives(NamedTuple):
    """What a file gives the links of other files."""

    symbols: str = ""  # a hash of what it defines and imports
    packages: tuple[str, ...] = ()
    c_names: frozenset[tuple[str, str]] = frozenset()  # (name, how the file has it)
    includes: str = ""
    module: str = ""

    def changed_from(self, path: str, old: _Gives) -> Iterator[str]:
        if self.symbols != old.symbols or self.packages != old.packages:
            yield f"f:{path}"
            yield from self.packages
            yield from old.packages
        if self.module != old.module:
            yield f"m:{path}"
        for name, _how in self.c_names ^ old.c_names:
            yield f"c:{name}"


class _Links(NamedTuple):
    edges: list[tuple[str, str]]
    rests_on: frozenset[str]
    imported: str  # a hash of the files it imports


class RememberedLinks:
    """The call links of one scan, taken from *memory* where they still hold.

    *rebound* are the files whose imports were resolved again.
    """

    def __init__(
        self,
        memory: ScanMemory,
        index: PolyglotSymbolIndex,
        js_modules: JsModules,
        symbols: Iterable[SymbolEntry],
        rebound: set[str],
    ) -> None:
        self._memory = memory
        self._seen: set[str] = set()
        self._js_modules = js_modules
        self.index = index
        self._changed: set[str] = set()
        if memory.active:
            self.index = _watched(index, self._seen)
            js_modules.watch(self._seen)
            self._plain = index
            self._changed = self._changed_keys(symbols, rebound)

    def of(self, path: str, imported: set[str] | None, make: Callable[[], list[CallEdge]]) -> list[CallEdge]:
        """The links of the calls in *path*; *make* works them out with ``index``."""
        if not self._memory.active:
            return make()
        files = digest(imported or set())
        for links in self._memory.remembered("links", path):
            if links.imported == files and links.rests_on.isdisjoint(self._changed):
                return [CallEdge(caller, callee) for caller, callee in links.edges]
        self._seen.clear()
        edges = make()
        self._memory.keep("links", path, _Links(
            [(e.caller_path, e.callee_path) for e in edges], frozenset(self._seen), files
        ))
        return edges

    # -- what changed --------------------------------------------------------------------------

    def _changed_keys(self, symbols: Iterable[SymbolEntry], rebound: set[str]) -> set[str]:
        by_file: dict[str, list[SymbolEntry]] = {}
        for symbol in symbols:
            by_file.setdefault(symbol.file_path, []).append(symbol)
        changed: set[str] = set()
        moved: set[str] = set()  # files whose own includes changed
        for path in self._memory.gone:
            for _, old in self._memory.before("gives", path):
                changed.update(_Gives().changed_from(path, old))
        for path, bound in self._plain.file_imports.items():
            lang = lang_for_path(path) or ""
            left_out = path in self._plain.unindexed_files
            js_targets = digest(self._js_modules.rests_on(path)) if lang in _TS_JS_LANGS else ""
            rests_on = (left_out, js_targets)
            known = [] if path in rebound else self._memory.remembered("gives", path)
            if known and known[0][0] == rests_on:
                continue
            gives = self._gives(path, lang, bound, by_file.get(path, []), left_out, js_targets)
            _, old = next(iter(self._memory.before("gives", path)), (None, _Gives()))
            changed.update(gives.changed_from(path, old))
            if gives.includes != old.includes:
                moved.add(path)
            self._memory.keep("gives", path, (rests_on, gives))
        if moved:
            # The links of a file that reaches one of these through its includes may change.
            includers = reversed_links(iter(self._plain.c_linkage.includes.items()))
            changed.update(f"i:{path}" for path in reach(moved, lambda f: includers.get(f, ())))
        self._memory.forget("links", self._plain.unindexed_files)  # not looked at below, so not kept current
        return changed

    def _gives(
        self, path: str, lang: str, bound: FileImports, symbols: list[SymbolEntry], left_out: bool, js_targets: str
    ) -> _Gives:
        defines = {
            (s.name, s.kind, s.parent, *sorted(_MODIFIERS.intersection(s.signature.split()))) for s in symbols
        }
        imports = replace(bound, file_set=frozenset(), c_functions={}, c_prototypes=set())
        packages: tuple[str, ...] = ()
        if bound.package and lang == "go":
            packages = (_package_key(("go", os.path.dirname(path), bound.package)),)
        elif bound.package and lang in _JVM_LANGS:
            packages = (_package_key((lang, bound.package)), f"j:{bound.package}")
        c_names: set[tuple[str, str]] = set()
        includes = ""
        if lang in _C_CPP_LANGS:
            c_names = {(name, "declares") for name in bound.c_prototypes}
            c_names |= {(name, f"defines {static}") for name, static in bound.c_functions.items()}
            includes = digest(bound.direct_files)
        module = digest([self._js_modules.module_of(path), js_targets]) if lang in _TS_JS_LANGS else ""
        return _Gives(digest([left_out, defines, imports]), packages, frozenset(c_names), includes, module)
