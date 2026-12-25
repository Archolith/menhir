"""What a TS/JS file exports: its default function or class, and its typed values.

Part of menhir.infrastructure.polyglot_treesitter; the import extractor records both on the file's
`FileImports`, so a name imported from the file can be followed to a method.
"""

from __future__ import annotations

from collections.abc import Container, Iterator
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import DEFAULT_EXPORT
from menhir.infrastructure.polyglot_treesitter_core import (
    _child_text_by_field, _first_child_of_types, _node_text,
)
from menhir.infrastructure.polyglot_treesitter_scope import (
    ts_known_class, ts_new_class, ts_variable_binding,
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


def exported_value_types(
    root: Node, data: bytes, lang: str, classes: Container[str]
) -> dict[str, str]:
    """Exported name -> the class of the module-level value it names (`export const a = new A()`).

    Only a name an `export` statement or a plain CommonJS export writes is recorded; one exported
    as two different things names no class. *classes* are the names the file may create with `new`.
    """
    local = _module_value_types(root, data, lang, classes)
    exported = _commonjs_values(root, data, local)
    for child in root.children:
        if child.type == "export_statement" and child.child_by_field_name("source") is None:
            for name, typ in _exported_by(child, data, local, classes):
                _add_value(exported, name, typ)
    return {name: typ for name, typ in exported.items() if typ}


def _add_value(types: dict[str, str], name: str, typ: str) -> None:
    types[name] = typ if types.get(name, typ) == typ else ""


def _exported_by(
    node: Node, data: bytes, local: dict[str, str], classes: Container[str]
) -> Iterator[tuple[str, str]]:
    """`(exported name, class)` for each value one `export` statement names."""
    default = _ts_js_default_export_of(node, data)
    if default:
        yield DEFAULT_EXPORT, local.get(default, "")
    elif any(child.type == "default" for child in node.children):
        made = ts_new_class(node, data)
        yield DEFAULT_EXPORT, made if ts_known_class(made, classes) else ""
    for var in _module_variables(node):
        name = _child_text_by_field(var, "name", data)
        yield name, local.get(name, "")
    clause = _first_child_of_types(node, ("export_clause",))
    for spec in clause.children if clause is not None else ():
        if spec.type == "export_specifier":
            written = _child_text_by_field(spec, "name", data)
            alias = _child_text_by_field(spec, "alias", data) or written
            if alias != "default":
                yield alias, local.get(written, "")


def _module_variables(node: Node) -> Iterator[Node]:
    """The declarators of a top-level statement that name one variable."""
    for decl in _ts_js_declarations(node):
        for var in decl.children:
            name = var.child_by_field_name("name") if var.type == "variable_declarator" else None
            if name is not None and name.type == "identifier":
                yield var


def _module_value_types(
    root: Node, data: bytes, lang: str, classes: Container[str]
) -> dict[str, str]:
    """Module-level variable -> its written type, else the class its `new` creates."""
    types: dict[str, str] = {}
    for child in root.children:
        for var in _module_variables(child):
            binding = ts_variable_binding(var, data, lang)
            known = not binding.made or ts_known_class(binding.type, classes)
            _add_value(types, _child_text_by_field(var, "name", data), binding.type if known else "")
    return types


def _commonjs_values(root: Node, data: bytes, local: dict[str, str]) -> dict[str, str]:
    """What top-level `module.exports = { a, b: c }` and `exports.a = b` export, by plain name."""
    types: dict[str, str] = {}
    replaced = False
    for child in root.children:
        assigned = _first_child_of_types(child, ("assignment_expression",))
        if child.type != "expression_statement" or assigned is None:
            continue
        target = _child_text_by_field(assigned, "left", data)
        value = assigned.child_by_field_name("right")
        if target == "module.exports":
            types, replaced = _object_values(value, data, local), True
            continue
        owner, _, name = target.rpartition(".")
        if owner == "module.exports" or (owner == "exports" and not replaced):
            _add_value(types, name, _named_value(value, data, local))
    return types


def _object_values(node: Node | None, data: bytes, local: dict[str, str]) -> dict[str, str]:
    """The `{ a, b: c }` entries of an object; any other entry may replace those before it."""
    types: dict[str, str] = {}
    for entry in node.named_children if node is not None and node.type == "object" else ():
        if entry.type == "shorthand_property_identifier":
            types[_node_text(entry, data).strip()] = _named_value(entry, data, local)
        elif entry.type == "pair":
            key = _child_text_by_field(entry, "key", data)
            types[key] = _named_value(entry.child_by_field_name("value"), data, local)
        elif entry.type != "comment":
            types.clear()
    return types


def _named_value(node: Node | None, data: bytes, local: dict[str, str]) -> str:
    """The class of the module-level variable *node* is the bare name of, else `""`."""
    named = node is not None and node.type in ("identifier", "shorthand_property_identifier")
    return local.get(_node_text(node, data).strip(), "") if named else ""
