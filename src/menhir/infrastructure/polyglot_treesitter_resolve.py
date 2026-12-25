"""Shared polyglot symbol index and type-declaration helpers.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable
from menhir.infrastructure.project_scanner_core import SymbolEntry
from menhir.infrastructure.polyglot_treesitter_bindings import FileImports
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS, _node_text, _sym_path, lang_for_path,
)


# A candidate that may exist in a file past the symbol cap (#1487): it is never a call's target, and
# beside one real match it leaves the call ambiguous. No symbol path contains a NUL.
HIDDEN = "\0hidden"


@dataclass(frozen=True)
class PolyglotSymbolIndex:
    """`tl_lookup` / `method_lookup` regrouped by file, built once per scan.

    Resolving against the flat lookups meant scanning every symbol in the project for each
    imported file of each source file; on a 936-file Kotlin repo that was the largest single cost.

    `package_functions` holds the same-package function lookup (#1523): a package key ->
    function name -> {file: symbol path}. `static_functions` holds the C/C++ names whose every
    definition in the file says `static`: only a companion source's own translation unit reaches
    those, never an includer that opened it through its header alone. `private_functions` holds
    the Kotlin names whose every definition in the file says `private`: another file of the
    package never reaches those. `jvm_types` holds the JVM package lookup: package name ->
    top-level type name -> files declaring it, where a Java and a Kotlin file of one package
    share an entry. `jvm_declared` holds, per file, every class name it declares, nested
    classes included.
    """

    functions: dict[str, dict[str, str]]  # file -> name -> symbol path
    methods: dict[str, dict[tuple[str, str], str]]  # file -> (class, name) -> symbol path
    methods_by_name: dict[str, dict[str, list[str]]]  # file -> name -> symbol paths
    package_functions: dict[tuple[str, ...], dict[str, dict[str, str]]] = field(
        default_factory=dict
    )
    static_functions: dict[str, set[str]] = field(default_factory=dict)
    private_functions: dict[str, set[str]] = field(default_factory=dict)
    file_imports: dict[str, FileImports] = field(default_factory=dict)
    package_files: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    jvm_types: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    jvm_declared: dict[str, set[str]] = field(default_factory=dict)
    unindexed_files: frozenset[str] = frozenset()  # past the project symbol cap, so none stored
    rust_enums: dict[str, set[str]] = field(default_factory=dict)  # file -> enum names
    classes: dict[str, dict[str, str]] = field(default_factory=dict)  # file -> name -> symbol path

    def find_function(self, file: str, name: str) -> str:
        """The symbol path, "" when *file* has no such function, HIDDEN when it cannot be told."""
        return self.functions.get(file, {}).get(name) or self._absent(file)

    def find_method(self, file: str, cls: str, name: str) -> str:
        """As `find_function`, for the method *name* of *cls*."""
        return self.methods.get(file, {}).get((cls, name)) or self._absent(file)

    def find_class(self, file: str, name: str) -> str:
        """As `find_function`, for a class."""
        return self.classes.get(file, {}).get(name) or self._absent(file)

    def _absent(self, file: str) -> str:
        return HIDDEN if file in self.unindexed_files else ""


def build_symbol_index(
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    file_imports: dict[str, FileImports] | None = None,
    symbols: Iterable[SymbolEntry] | None = None,
    unindexed_files: Iterable[str] = (),
) -> PolyglotSymbolIndex:
    functions: dict[str, dict[str, str]] = {}
    methods: dict[str, dict[tuple[str, str], str]] = {}
    by_name: dict[str, dict[str, list[str]]] = {}
    for (fp, name), sp in tl_lookup.items():
        functions.setdefault(fp, {})[name] = sp
    for (fp, cls, name), sp in method_lookup.items():
        methods.setdefault(fp, {})[(cls, name)] = sp
        by_name.setdefault(fp, {}).setdefault(name, []).append(sp)
    jvm_types, jvm_declared = _jvm_class_index(file_imports, methods)
    return PolyglotSymbolIndex(
        functions,
        methods,
        by_name,
        _package_function_index(functions, file_imports),
        _static_function_names(symbols),
        _private_function_names(symbols),
        file_imports if file_imports is not None else {},
        _package_file_index(file_imports),
        jvm_types,
        jvm_declared,
        frozenset(unindexed_files),
        _rust_enum_names(symbols),
        _classes_by_file(symbols),
    )


def _classes_by_file(symbols: Iterable[SymbolEntry] | None) -> dict[str, dict[str, str]]:
    classes: dict[str, dict[str, str]] = {}
    nested: dict[tuple[str, str], list[str]] = {}
    for sym in symbols or ():
        if sym.kind == "class":
            name = f"{sym.parent}.{sym.name}" if sym.parent else sym.name
            classes.setdefault(sym.file_path, {})[name] = _sym_path(sym)
            nested.setdefault((sym.file_path, sym.name), []).append(_sym_path(sym))
    for (file, name), paths in nested.items():  # a nested class goes by its own name when the file has one such
        if (only := _unique(paths)) is not None:
            classes[file].setdefault(name, only)
    return classes


def _package_key(file: str, file_imports: FileImports) -> tuple[str, ...] | None:
    """The declared package a file belongs to, keyed by language.

    Go packages are (directory, package clause), so a `package foo_test` file never sees `foo`
    unqualified; Kotlin files are keyed by their `package` header.
    """
    if not file_imports.package:
        return None
    lang = lang_for_path(file)
    if lang == "go":
        return ("go", os.path.dirname(file), file_imports.package)
    if lang in ("kotlin", "java"):
        return (lang, file_imports.package)
    return None


def _package_function_index(
    functions: dict[str, dict[str, str]],
    file_imports: dict[str, FileImports] | None,
) -> dict[tuple[str, ...], dict[str, dict[str, str]]]:
    """Package key -> function name -> {file: symbol path}, built once per scan."""
    if not file_imports:
        return {}
    out: dict[tuple[str, ...], dict[str, dict[str, str]]] = {}
    for file, bound in file_imports.items():
        key = _package_key(file, bound)
        if key is None:
            continue
        table = out.setdefault(key, {})
        for name, sp in functions.get(file, {}).items():
            table.setdefault(name, {})[file] = sp
    return out


def _package_file_index(
    file_imports: dict[str, FileImports] | None,
) -> dict[tuple[str, ...], list[str]]:
    """Package key -> files declaring that package, built once per scan."""
    if not file_imports:
        return {}
    out: dict[tuple[str, ...], list[str]] = {}
    for file, bound in file_imports.items():
        key = _package_key(file, bound)
        if key is not None:
            out.setdefault(key, []).append(file)
    return out


def _jvm_class_index(
    file_imports: dict[str, FileImports] | None,
    methods: dict[str, dict[tuple[str, str], str]],
) -> tuple[dict[str, dict[str, list[str]]], dict[str, set[str]]]:
    """JVM package -> top-level type -> files, and file -> every class it declares.

    A Java and a Kotlin file of one package share an entry. Nested classes are left out of the
    type lookup but kept in the per-file declared set. Built once per scan.
    """
    types: dict[str, dict[str, list[str]]] = {}
    declared: dict[str, set[str]] = {
        file: {cls for cls, _name in table} for file, table in methods.items()
    }
    for file, bound in (file_imports or {}).items():
        declared.setdefault(file, set()).update(bound.class_fields)
        if bound.package and lang_for_path(file) in ("java", "kotlin"):
            by_name = types.setdefault(bound.package, {})
            for name in bound.top_level_types:
                by_name.setdefault(name, []).append(file)
    return types, {file: names for file, names in declared.items() if names}


def _static_function_names(symbols: Iterable[SymbolEntry] | None) -> dict[str, set[str]]:
    """C/C++ functions whose every definition in the file says `static`.

    A name defined both statically and publicly in one file is still reachable by that name: only
    a name that is static throughout is invisible to an includer.
    """
    return _modifier_function_names(symbols, _C_CPP_LANGS, "static")


def _private_function_names(symbols: Iterable[SymbolEntry] | None) -> dict[str, set[str]]:
    """Kotlin functions whose every definition in the file says `private`.

    A name also defined publicly in that file stays visible: only a name that is private
    throughout is invisible to another file of the package.
    """
    return _modifier_function_names(symbols, frozenset({"kotlin"}), "private")


def _modifier_function_names(
    symbols: Iterable[SymbolEntry] | None, langs: frozenset[str], modifier: str
) -> dict[str, set[str]]:
    """Functions of *langs* files whose every definition's signature says *modifier*."""
    totals: dict[tuple[str, str], int] = {}
    marked: dict[tuple[str, str], int] = {}
    for sym in symbols or ():
        if sym.kind != "function" or lang_for_path(sym.file_path) not in langs:
            continue
        key = (sym.file_path, sym.name)
        totals[key] = totals.get(key, 0) + 1
        if modifier in sym.signature.split():
            marked[key] = marked.get(key, 0) + 1
    out: dict[str, set[str]] = {}
    for key, total in totals.items():
        if marked.get(key, 0) == total:
            out.setdefault(key[0], set()).add(key[1])
    return out


def _rust_enum_names(symbols: Iterable[SymbolEntry] | None) -> dict[str, set[str]]:
    """Rust files' enum names: their class symbols whose signature says `enum`."""
    out: dict[str, set[str]] = {}
    for sym in symbols or ():
        if sym.kind != "class" or lang_for_path(sym.file_path) != "rust":
            continue
        if "enum" in sym.signature.split():
            out.setdefault(sym.file_path, set()).add(sym.name)
    return out


def _unique(paths: list[str]) -> str | None:
    return paths[0] if paths and paths[0] != HIDDEN and len(set(paths)) == 1 else None


_DECL_NODE_TYPES = frozenset({
    "field_declaration", "formal_parameter", "local_variable_declaration",  # Java, C++, Go, Rust
    "parameter_declaration", "var_spec", "declaration",  # Go, C/C++
    "public_field_definition", "required_parameter", "optional_parameter",  # TS
    "variable_declarator", "let_declaration", "parameter",  # TS, Rust
    "class_parameter", "variable_declaration",  # Kotlin (no field names; see below)
})


_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::)[A-Za-z_][A-Za-z0-9_]*)*")


_TYPE_QUALIFIERS = frozenset({"const", "mut", "dyn", "impl", "struct", "class", "volatile"})


def _type_name(text: str) -> str:
    """`*hybrid.Searcher` -> `hybrid.Searcher`, `ns::T` -> `T`, `: Store` -> `Store`."""
    for m in _TYPE_NAME.finditer(text):
        if m.group(0) not in _TYPE_QUALIFIERS:
            return m.group(0).rsplit("::", 1)[-1]
    return ""


def _decl_name(node: Any, data: bytes) -> str:
    """The bound identifier, looking through declarators (`*p`, `&r`, `x = ...`) but never
    into a function declarator, which declares a function rather than a typed name."""
    if node.type.endswith("identifier"):
        return _node_text(node, data).strip()
    if "declarator" not in node.type or node.type == "function_declarator":
        return ""
    for ch in node.children:
        name = _decl_name(ch, data)
        if name:
            return name
    return ""
