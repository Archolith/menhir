"""Shared polyglot symbol index and type-declaration helpers.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable
from menhir.infrastructure.project_scanner_core import SymbolEntry
from menhir.infrastructure.polyglot_treesitter_bindings import FileImports
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS, _node_text, lang_for_path,
)

if TYPE_CHECKING:
    from tree_sitter import Node


@dataclass(frozen=True)
class PolyglotSymbolIndex:
    """`tl_lookup` / `method_lookup` regrouped by file, built once per scan.

    Resolving against the flat lookups meant scanning every symbol in the project for each
    imported file of each source file; on a 936-file Kotlin repo that was the largest single cost.

    `package_functions` holds the same-package function lookup (#1523): a package key ->
    function name -> {file: symbol path}. `static_functions` holds the C/C++ functions whose
    signature says `static`: an includer cannot reach those.
    """

    functions: dict[str, dict[str, str]]  # file -> name -> symbol path
    methods: dict[str, dict[tuple[str, str], str]]  # file -> (class, name) -> symbol path
    methods_by_name: dict[str, dict[str, list[str]]]  # file -> name -> symbol paths
    package_functions: dict[tuple[str, ...], dict[str, dict[str, str]]] = field(
        default_factory=dict
    )
    static_functions: dict[str, set[str]] = field(default_factory=dict)


def build_symbol_index(
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    file_imports: dict[str, FileImports] | None = None,
    symbols: Iterable[SymbolEntry] | None = None,
) -> PolyglotSymbolIndex:
    functions: dict[str, dict[str, str]] = {}
    methods: dict[str, dict[tuple[str, str], str]] = {}
    by_name: dict[str, dict[str, list[str]]] = {}
    for (fp, name), sp in tl_lookup.items():
        functions.setdefault(fp, {})[name] = sp
    for (fp, cls, name), sp in method_lookup.items():
        methods.setdefault(fp, {})[(cls, name)] = sp
        by_name.setdefault(fp, {}).setdefault(name, []).append(sp)
    return PolyglotSymbolIndex(
        functions,
        methods,
        by_name,
        _package_function_index(functions, file_imports),
        _static_function_names(symbols),
    )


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
    if lang == "kotlin":
        return ("kotlin", file_imports.package)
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


def _static_function_names(symbols: Iterable[SymbolEntry] | None) -> dict[str, set[str]]:
    """C/C++ functions whose own signature says `static`: not visible to an includer."""
    out: dict[str, set[str]] = {}
    for sym in symbols or ():
        if sym.kind != "function" or lang_for_path(sym.file_path) not in _C_CPP_LANGS:
            continue
        if "static" in sym.signature.split():
            out.setdefault(sym.file_path, set()).add(sym.name)
    return out


def _unique(paths: list[str]) -> str | None:
    return paths[0] if paths and len(set(paths)) == 1 else None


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
    """`*hybrid.Searcher` -> `Searcher`, `: Store` -> `Store`, `&mut Foo` -> `Foo`."""
    for m in _TYPE_NAME.finditer(text):
        if m.group(0) not in _TYPE_QUALIFIERS:
            return re.split(r"\.|::", m.group(0))[-1]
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


def _decl_type(node: Node, data: bytes) -> tuple[str, str]:
    """`(name, written type text)` of one declaration node, or `("", "")` when it has no type."""
    type_node = node.child_by_field_name("type")
    name_node = (
        node.child_by_field_name("name")
        or node.child_by_field_name("pattern")
        or node.child_by_field_name("declarator")
    )
    if type_node is None or name_node is None:
        # Kotlin: `simple_identifier ':' user_type` children with no field names.
        ids = [c for c in node.children if c.type == "simple_identifier"]
        types = [c for c in node.children if c.type in ("user_type", "nullable_type")]
        if not ids or not types:
            return "", ""
        name_node, type_node = ids[0], types[0]
    return _decl_name(name_node, data), _node_text(type_node, data)
