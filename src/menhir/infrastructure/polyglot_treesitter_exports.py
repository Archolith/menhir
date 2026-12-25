"""What a TS/JS file exports: its default function or class.

Part of menhir.infrastructure.polyglot_treesitter; the import extractor records it on the file's
`FileImports`, so a name imported from the file can be followed to a method.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_core import (
    _child_text_by_field, _first_child_of_types, _node_text,
)

if TYPE_CHECKING:
    from tree_sitter import Node


_TS_DECLARATION_NODES = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration",
})
_TS_DECLARED_NODES = _TS_DECLARATION_NODES | frozenset({"lexical_declaration", "variable_declaration"})
_TS_FUNCTION_VALUES = frozenset({
    "arrow_function", "function_expression", "function", "generator_function",
})


def _ts_js_default_export_name(root: Node, data: bytes) -> str:
    """The local function or class a TS/JS file default-exports, `""` when it exports anything else.

    `export default function f`, `export default class C`, `export default f` and
    `export { C as default }` name a local function or class declaration. An object literal, an
    instance, an anonymous default, a re-export and a file without a default export name nothing.
    """
    declared = _ts_js_declared_names(root, data)
    for child in root.children:
        if child.type != "export_statement":
            continue
        name = _ts_js_default_export_of(child, data)
        if name:
            return name if name in declared else ""
    return ""


def _ts_js_declared_names(root: Node, data: bytes) -> set[str]:
    """The functions and classes a TS/JS file declares at its top level, exported or not."""
    names: set[str] = set()
    for child in root.children:
        for node in _ts_js_declarations(child):
            names |= _ts_js_declaration_names(node, data)
    return names


def _ts_js_declarations(node: Node) -> list[Node]:
    """The declaration nodes *node* holds, an `export` wrapper unwrapped."""
    if node.type == "export_statement":
        return [child for child in node.children if child.type in _TS_DECLARED_NODES]
    return [node] if node.type in _TS_DECLARED_NODES else []


def _ts_js_declaration_names(node: Node, data: bytes) -> set[str]:
    """The names a declaration node gives to a function or a class."""
    if node.type in _TS_DECLARATION_NODES:
        name = _child_text_by_field(node, "name", data)
        return {name} if name else set()
    return {
        name
        for decl in node.children
        if decl.type == "variable_declarator" and _ts_js_function_value(decl)
        for name in (_child_text_by_field(decl, "name", data),)
        if name
    }


def _ts_js_function_value(declarator: Node) -> bool:
    """Whether a declarator's value is a function written where it is declared."""
    value = declarator.child_by_field_name("value")
    return value is not None and value.type in _TS_FUNCTION_VALUES


def _ts_js_default_export_of(node: Node, data: bytes) -> str:
    """The name a TS/JS `export ... default` statement writes, `""` when it writes none."""
    if node.child_by_field_name("source") is not None:
        return ""
    if any(child.type == "default" for child in node.children):
        return _ts_js_default_value_name(node, data)
    return _ts_js_default_specifier_name(node, data)


def _ts_js_default_value_name(node: Node, data: bytes) -> str:
    """The name of `export default function f` / `class C` / `f`, `""` for any other value."""
    for child in node.children:
        if child.type in _TS_DECLARATION_NODES:
            return _child_text_by_field(child, "name", data)
    value = node.child_by_field_name("value")
    if value is not None and value.type == "identifier":
        return _node_text(value, data).strip()
    return ""


def _ts_js_default_specifier_name(node: Node, data: bytes) -> str:
    """The name `export { C as default }` renames, `""` when the clause names no default."""
    clause = _first_child_of_types(node, ("export_clause",))
    for spec in clause.children if clause is not None else ():
        if spec.type != "export_specifier":
            continue
        if _child_text_by_field(spec, "alias", data) == "default":
            return _child_text_by_field(spec, "name", data)
    return ""
